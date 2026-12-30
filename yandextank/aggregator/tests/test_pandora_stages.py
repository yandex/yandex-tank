"""
Пулы Pandora по очереди (pools_as_stages) от phout до слушателя TankAggregator, то есть до автостопа. Классы танка
настоящие, подставные только часы и сама Pandora.
"""

from collections import Counter
from unittest.mock import MagicMock

import pytest

from yandextank.aggregator import TankAggregator, aggregator, chopper
from yandextank.aggregator.aggregator import DataPoller
from yandextank.common.interfaces import StatsReader
from yandextank.plugins.Pandora import Plugin

START = 1_700_000_000
MAX_WAIT = 31


class Shooting:
    """
    Часы, которые идут, пока спит поллер, и Pandora на них. Pandora сбрасывает phout раз в секунду, а файл пула
    дописывает до конца на его последнем ответе, раньше первого выстрела следующего.
    """

    def __init__(self, tmp_path, pools, pools_as_stages, poll_phase=0.0, stop_at=float('inf'), files=None):
        self.now = poll_phase
        self.pools = [sorted(responses) for responses in pools]
        self.written = [0] * len(pools)
        self.stop_at = stop_at
        self.delivered = []

        core = MagicMock()
        core.get_option.return_value = MAX_WAIT
        config = {
            'pools': [
                {'gun': {}, 'result': {'type': 'phout', 'destination': f'{tmp_path}/{file}'}}
                for file in files or [f'{n}.log' for n in range(len(pools))]
            ]
        }
        if pools_as_stages is not None:
            config['pools_as_stages'] = pools_as_stages
        self.plugin = Plugin(core, {}, 'pandora')
        self.plugin.config_contents = self.plugin.patch_config(config)
        self.plugin._add_report_files_to_artifacts()
        self.plugin.get_stats_reader = MagicMock
        last_response = max(responses[-1] for responses in self.pools)
        self.plugin.process = MagicMock()
        self.plugin.process.poll = lambda: 0 if self.now >= last_response else None
        readers = self.plugin.get_reader()
        for reader in readers:
            # Буфер по умолчанию, 50 МБ, выделяется на каждое чтение: 50 мс вместо долей миллисекунды.
            reader.cache_size = 64 * 1024
        self.plugin.get_reader = lambda: readers

    def time(self):
        return START + self.now

    def sleep(self, seconds):
        self.now += seconds
        for n, responses in enumerate(self.pools):
            flushed = self.now if responses[-1] <= self.now else int(self.now)
            ready = [r for r in responses[self.written[n] :] if r <= min(flushed, self.stop_at)]
            if ready:
                self.written[n] += len(ready)
                with open(self.plugin.report_files[n], 'a') as phout:
                    phout.writelines(f'{START + r:.3f}\tpool{n}' + '\t0' * 9 + '\t200\n' for r in ready)
        # Ядро танка опрашивает агрегатор и генератор раз в полсекунды, столько же спит и поллер.
        self.tank_aggregator.is_test_finished()
        if self.now < self.stop_at:
            self.plugin.is_test_finished()
        else:
            self.plugin.end_test(1)

    def on_aggregated_data(self, data, stats):
        self.delivered.append((data['ts'] - START, data['counted_rps'], self.now))

    def run(self, monkeypatch):
        monkeypatch.setattr(aggregator, 'time', self)
        monkeypatch.setattr(chopper, 'time', self)
        # Гистограммы и квантили здесь ни при чём, а стоят секунды на каждый тест.
        monkeypatch.setattr(TankAggregator, 'load_config', staticmethod(dict))
        self.tank_aggregator = TankAggregator(self.plugin, DataPoller(poll_period=0.5, max_wait=MAX_WAIT))
        # Статистика генератора приходит своим путём и здесь не держит секунды.
        self.tank_aggregator.stat_cache = {
            START + second: StatsReader.stats_item(START + second, 1, 1) for second in range(1000)
        }
        self.tank_aggregator.add_result_listener(self)
        self.tank_aggregator.start_test()
        self.tank_aggregator.drain.join(40)
        self.tank_aggregator.stats_drain.join(40)
        assert self.tank_aggregator.is_aggr_finished()
        # Данные закончились вместе с генератором, а не раньше.
        assert self.plugin.output_finished.is_set()
        self.tank_aggregator.end_test(0)
        assert self.tank_aggregator.errors == []
        return self

    @property
    def lags(self):
        """Сколько прошло от начала секунды до её передачи автостопу."""
        return {second: at - second for second, _, at in self.delivered}

    def assert_nothing_lost(self):
        """Каждая секунда пришла один раз и со всеми ответами."""
        delivered = sorted((second, responses) for second, responses, _ in self.delivered)
        sent = Counter(int(r) for pool in self.pools for r in pool if r <= self.stop_at)
        assert delivered == sorted(sent.items())


def load(start, stop, rps=2):
    return [start + n / rps for n in range((stop - start) * rps)]


def test_stages_without_pauses(tmp_path, monkeypatch):
    pools = [load(60 * n, 60 * (n + 1)) for n in range(5)]
    shooting = Shooting(tmp_path, pools, pools_as_stages=True).run(monkeypatch)
    shooting.assert_nothing_lost()
    assert len(shooting.delivered) == 300
    assert max(shooting.lags.values()) <= 5


def test_pause_before_stage_delays_only_last_second(tmp_path, monkeypatch):
    pools = [load(80 * n + 20, 80 * (n + 1)) for n in range(5)]
    shooting = Shooting(tmp_path, pools, pools_as_stages=True).run(monkeypatch)
    shooting.assert_nothing_lost()
    last_seconds = {80 * (n + 1) - 1 for n in range(5)}
    assert max(lag for second, lag in shooting.lags.items() if second in last_seconds) <= 25
    assert max(lag for second, lag in shooting.lags.items() if second not in last_seconds) <= 5


@pytest.mark.parametrize('poll_phase', [0.0, 0.2])
def test_pause_before_stage_longer_than_max_wait(tmp_path, monkeypatch, poll_phase):
    pools = [load(160 * n + 40, 160 * (n + 1)) for n in range(3)]
    shooting = Shooting(tmp_path, pools, pools_as_stages=True, poll_phase=poll_phase).run(monkeypatch)
    shooting.assert_nothing_lost()
    assert max(shooting.lags.values()) <= 32


@pytest.mark.parametrize(
    'pools',
    [
        [load(0, 20) + load(60, 80), load(80, 100)],
        [load(0, 20), load(20, 40) + load(80, 100)],
    ],
    ids=['first', 'last'],
)
def test_silence_inside_stage_longer_than_max_wait(tmp_path, monkeypatch, pools):
    # Стадия ждёт зависший ответ 40 с: её файл ещё не закрыт, и строки после тишины пропасть не должны.
    shooting = Shooting(tmp_path, pools, pools_as_stages=True).run(monkeypatch)
    shooting.assert_nothing_lost()


def test_short_stage(tmp_path, monkeypatch):
    pools = [load(0, 10), [9.501], [9.502], load(10, 20)]
    shooting = Shooting(tmp_path, pools, pools_as_stages=True).run(monkeypatch)
    shooting.assert_nothing_lost()
    assert (9, 4) in [(second, responses) for second, responses, _ in shooting.delivered]


def test_stop_in_the_middle_of_the_queue(tmp_path, monkeypatch):
    pools = [load(60 * n, 60 * (n + 1)) for n in range(5)]
    shooting = Shooting(tmp_path, pools, pools_as_stages=True, stop_at=90).run(monkeypatch)
    shooting.assert_nothing_lost()
    assert shooting.now <= 92


@pytest.mark.parametrize('pools_as_stages', [True, False])
def test_shared_file_is_read_once(tmp_path, monkeypatch, pools_as_stages):
    pools = [load(0, 20), load(20, 40), load(40, 60)]
    files = ['phout.log', './phout.log', 'phout.log']
    shooting = Shooting(tmp_path, pools, pools_as_stages, files=files).run(monkeypatch)
    shooting.assert_nothing_lost()
    assert max(shooting.lags.values()) <= 5


@pytest.mark.parametrize('files', [['a', 'a', 'b'], ['a', 'b', 'b'], ['a', 'b', 'a']])
def test_file_shared_by_some_stages(tmp_path, monkeypatch, files):
    # Перед каждой стадией пауза дольше max_wait: в общем файле она выглядит как тишина после первых данных.
    pools = [load(0, 10), load(50, 60), load(100, 110)]
    Shooting(tmp_path, pools, pools_as_stages=True, files=files).run(monkeypatch).assert_nothing_lost()


@pytest.mark.parametrize('pools_as_stages', [None, False])
def test_simultaneous_pools(tmp_path, monkeypatch, pools_as_stages):
    # Второй пул стреляет раньше первого: данные в его файле не значат, что первый закончился.
    pools = [load(40, 60), load(0, 60)]
    shooting = Shooting(tmp_path, pools, pools_as_stages).run(monkeypatch)
    shooting.assert_nothing_lost()
    assert len(shooting.delivered) == 60
    assert max(lag for second, lag in shooting.lags.items() if second >= 40) <= 5
