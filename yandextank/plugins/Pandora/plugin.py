import datetime
import json
import logging
import subprocess
import time
import os
import re
import selectors
import shutil

from threading import Event
from typing import Optional

import yaml

from load.contrib.netort.resource import TempDownloaderOpenerProtocol
from yandextank.plugins.Pandora.sample_reader import SampleReader, SampleWatcher
from yandextank.plugins.Pandora.output_log_reader import PandoraOutputReader, tail_lines_after

from .reader import PandoraStatsReader
from .stages import is_idle_step, pool_stages
from ..Console import Plugin as ConsolePlugin
from ..Console import screen as ConsoleScreen
from ..Phantom import PhantomReader, string_to_df
from ...common.interfaces import AbstractInfoWidget, GeneratorPlugin, SequentialReaders
from ...common.util import expand_to_seconds, FileMultiReader

logger = logging.getLogger(__name__)


class Plugin(GeneratorPlugin):
    """Pandora load generator plugin"""

    OPTION_CONFIG = 'config'
    SECTION = 'pandora'
    DEFAULT_REPORT_TYPE = 'phout'
    DEFAULT_REPORT_FILE = 'phout.log'
    DEFAULT_EXPVAR_PORT = 1234

    def __init__(self, core, cfg, name):
        super(Plugin, self).__init__(core, cfg, name)
        self.output_finished = Event()
        self.enum_ammo = False
        self.pandora_cmd = None
        self.pandora_config_file = None
        self.pandora_custom_phout: Optional[str] = self.get_option('pandora_custom_phout')
        self.config_contents = None
        self.custom_config = False
        self.expvar = self.get_option('expvar')
        self.expvar_enabled = bool(self.expvar)
        self.expvar_port = self.DEFAULT_EXPVAR_PORT
        self.managed_expvar = False
        self._managed_control_fd = None
        self.report_files = None
        self.__address = None
        self.__schedule = None
        self.ammofile = None
        self.process_stderr_file = None
        self.output_event_reader: PandoraOutputReader | None = None
        self._reported_crash_tail = False
        self.resources = []
        self.sample_readers: list[SampleReader] = []
        self.sample_watcher: SampleWatcher | None = None

    @staticmethod
    def get_key():
        return __file__

    def get_available_options(self):
        opts = ['pandora_cmd', 'buffered_seconds', 'config_content', 'config_file', 'pandora_custom_phout']
        return opts

    def configure(self):
        self.report_files = [self.get_option('report_file')]
        self.buffered_seconds = self.get_option('buffered_seconds')
        self.affinity = self.get_option('affinity', '')
        self.resources = self.get_option('resources')
        self.disable_sample_reader = self.get_option('disable_sample_reader', False)

    def prepare_resources(self):
        # if we use custom pandora binary, we can download it and make it executable
        self.pandora_cmd = self.get_resource(self.get_option('pandora_cmd'), './pandora', permissions=0o755)

        # download all resources from self.get_options('resources')
        if len(self.resources) > 0:
            for resource in self.resources:
                self.get_resource(resource['src'], resource['dst'])

        # get config_contents and patch it: expand resources via resource manager
        # config_content option has more priority over config_file
        if self.get_option('config_content'):
            logger.info('Found config_content option configuration')
            self.config_contents = self.__patch_raw_config_and_dump(self.get_option('config_content'))
        elif self.get_option('config_file'):
            logger.info('Found config_file option configuration')
            with open(self.get_option('config_file'), 'rb') as config:
                external_file_config_contents = yaml.load(config.read(), Loader=yaml.FullLoader)
            self.config_contents = self.__patch_raw_config_and_dump(external_file_config_contents)
        else:
            raise RuntimeError('Neither pandora.config_content, nor pandora.config_file specified')
        logger.debug('Config after parsing for patching: %s', self.config_contents)

        self._add_report_files_to_artifacts()

    def _add_report_files_to_artifacts(self):
        # find report filename and add to artifacts
        result_field_name = 'destination' if not self.pandora_custom_phout else self.pandora_custom_phout

        errors = []
        self.report_files = []
        for i, pool in enumerate(self.config_contents['pools']):
            phout_path = pool.get('result', {}).get(result_field_name)
            if not phout_path:
                errors.append(i)
                continue
            self.report_files.append(phout_path)
        if errors:
            raise RuntimeError(f'result.{result_field_name} config section is missing in pandora pools: {errors}')

        for f in self.report_files:
            with open(f, 'w'):
                pass
            self.core.add_artifact_file(f)

    def __patch_raw_config_and_dump(self, cfg_dict):
        if not cfg_dict:
            raise RuntimeError('Empty pandora config')
        self._configure_expvar_mode(cfg_dict)
        # patch
        config_content = self.patch_config(cfg_dict)
        # dump
        self.pandora_config_file = self.core.mkstemp('.yaml', 'pandora_config_')
        self.core.add_artifact_file(self.pandora_config_file)
        with open(self.pandora_config_file, 'w') as config_file:
            yaml.dump(config_content, config_file)
        return config_content

    def _supports_managed_expvar(self):
        try:
            result = subprocess.run([self.pandora_cmd, '-capabilities'], capture_output=True, text=True, timeout=15)
            capability = json.loads(result.stdout).get('managed_expvar_fd') if result.returncode == 0 else None
            return type(capability) is int and capability == 1
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, AttributeError):
            return False

    def _configure_expvar_mode(self, config):
        monitoring = config.get('monitoring')
        explicit = isinstance(monitoring, dict) and 'expvar' in monitoring
        self.managed_expvar = not explicit and self._supports_managed_expvar()

    @staticmethod
    def _read_managed_port(fd):
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            if not selector.select(5):
                raise TimeoutError('Pandora did not report managed expvar endpoint')
        announcement = os.read(fd, 256)
        try:
            if not announcement.endswith(b'\n'):
                raise ValueError('Incomplete managed expvar announcement')
            message = json.loads(announcement)
            endpoint = message['expvar']
            match = re.fullmatch(r'127\.0\.0\.1:(\d{1,5})', endpoint)
            if message['version'] != 1 or not match or not 1 <= int(match.group(1)) <= 65535:
                raise ValueError('Invalid managed expvar endpoint')
            return int(match.group(1))
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError('Invalid Pandora managed expvar announcement') from exc

    def patch_config(self, config):
        """
        download remote resources, replace links with local filenames
        add result file section
        :param dict config: pandora config
        """
        # Always materialize expvar in the Pandora config. The deprecated
        # plugin option only adds the legacy ``-expvar`` CLI flag, which is a
        # no-op in newer Pandora versions.
        monitoring = config.get('monitoring')
        if isinstance(monitoring, dict):
            if 'expvar' not in monitoring:
                monitoring['expvar'] = {
                    'enabled': True,
                    'port': self.DEFAULT_EXPVAR_PORT,
                }
        elif not monitoring:
            config['monitoring'] = {
                'expvar': {
                    'enabled': True,
                    'port': self.DEFAULT_EXPVAR_PORT,
                }
            }

        # Read the effective config after patching. Reset the values first so
        # repeated calls cannot retain settings from a previous config.
        self.expvar_enabled = bool(self.expvar)
        self.expvar_port = self.DEFAULT_EXPVAR_PORT
        monitoring = config.get('monitoring')
        if isinstance(monitoring, dict):
            expvar = monitoring.get('expvar')
            if isinstance(expvar, dict):
                self.expvar_enabled = expvar.get('enabled')
                if expvar.get('port'):
                    self.expvar_port = expvar.get('port')

        # FIXME this is broken for custom ammo providers due to interface incompatibility
        # FIXME refactor pandora plx
        max_wait = self.core.get_option('core', 'aggregator_max_wait')
        for n, pool in enumerate(config['pools']):
            check_idle_gaps(n, pool.get('rps'), max_wait)

            # Patch ammo file
            if pool.get('ammo', {}).get('file', ''):
                self.ammofile = pool['ammo']['file']
                opener = self.core.resource_manager.get_opener(self.ammofile)
                if isinstance(opener, TempDownloaderOpenerProtocol):
                    pool['ammo']['file'] = opener.download_file(True, try_ungzip=True)
                else:
                    pool['ammo']['file'] = opener.filename

            # Patch phout path
            result_config = pool.get('result', {})
            if self.pandora_custom_phout:
                self._validate_custom_result_section(pool_number=n, config=result_config)
            else:
                pool['result'] = self._ensure_phout_result_section(pool_number=n, config=result_config)

            # Patch answlog path
            if pool.get('gun').get('answlog'):
                answ = pool.get('gun').get('answlog')
                if answ.get('enabled') is True:
                    if not answ.get('path'):
                        answ_path = self.core.mkstemp('.log', 'answ_')
                        logger.warning(
                            'Seems like pandora answer log file not specified... adding default path: %s', answ_path
                        )
                        self.core.add_artifact_file(answ_path)
                        config['pools'][n]['gun']['answlog']['path'] = answ_path
                    else:
                        answ_path = answ.get('path')
                        self.core.add_artifact_file(answ_path)

        return config

    def _validate_custom_result_section(self, pool_number, config):
        if not isinstance(config, dict) or self.pandora_custom_phout not in config:
            error_message: str = 'Missing %s in pool %s'
            error_args: tuple[str, str] = (f'result.{self.pandora_custom_phout}', f'#{pool_number}')
            logger.error(error_message, *error_args)
            raise RuntimeError(error_message % error_args)

    def _ensure_phout_result_section(self, pool_number, config) -> dict:
        if not isinstance(config, dict) or config.get('type') != self.DEFAULT_REPORT_TYPE:
            logger.warning(
                'Missing %s in pool %s - will use default',
                f'result.type=\'{self.DEFAULT_REPORT_TYPE}\'',
                f'#{pool_number}',
            )
            config = self._make_default_result_section(pool_number)

        return config

    def _make_default_result_section(self, n) -> dict:
        return {
            'type': self.DEFAULT_REPORT_TYPE,
            'destination': f'{n}_{self.DEFAULT_REPORT_FILE}',
        }

    @property
    def address(self):
        if not self.__address:
            for pool in self.config_contents['pools']:
                if pool.get('gun', {}).get('target'):
                    self.__address = pool.get('gun', {}).get('target')
                    break
            else:
                self.__address = 'unknown'
        return self.__address

    @property
    def schedule(self):
        if not self.__schedule:
            for pool in self.config_contents['pools']:
                if pool.get('rps'):
                    self.__schedule = pool.get('rps')
                    break
            else:
                self.__schedule = 'unknown'
        return self.__schedule

    def get_info(self):
        return self.Info(
            address=self.address,
            ammo_file=self.ammofile,
            duration=0,
            instances=0,
            loop_count=0,
            port=self.address.split(':')[-1],
            rps_schedule=self.schedule,
        )

    def get_reader(self, parser=string_to_df):
        stages = pool_stages(self.config_contents)
        if self.reader is None:
            # Пулы могут писать в один файл, а читать его надо один раз.
            first_stage, last_stage = {}, {}
            for n, stage in enumerate(stages):
                for pool in stage:
                    path = os.path.realpath(self.report_files[pool])
                    first_stage.setdefault(path, n)
                    last_stage[path] = n
            self.reader = []
            for path in first_stage:
                # Файл закончен, когда начался другой, который до этого пустовал. Если к файлу ещё вернётся
                # одна из следующих стадий, читаем его до конца стрельбы, а файлы между ними — после.
                later_files = [later for later in first_stage if first_stage[later] > last_stage[path]]
                self.reader.append(FileMultiReader(path, _PhoutFinished(self.output_finished, later_files)))
        readers = [PhantomReader(reader.get_file(), parser=parser) for reader in self.reader]
        return SequentialReaders(readers) if len(stages) > 1 else readers

    def get_stats_reader(self):
        if self.stats_reader is None:
            self.stats_reader = PandoraStatsReader(
                self.expvar_enabled, None if self.managed_expvar else self.expvar_port
            )
        return self.stats_reader

    def get_resource(self, resource, dst, permissions=0o644):
        opener = self.core.resource_manager.get_opener(resource)
        if isinstance(opener, TempDownloaderOpenerProtocol):
            tmp_path = opener.download_file(True, try_ungzip=True)
            shutil.copy(tmp_path, dst)
            logger.info('Successfully moved resource %s', dst)
        else:
            dst = opener.filename
        try:
            os.chmod(dst, permissions)
        except OSError:
            logger.warning('Cannot change permissions to %s', dst)
        return dst

    def prepare_test(self):
        self.prepare_resources()
        self.init_sample_reading()

        try:
            console = self.core.get_plugin_of_type(ConsolePlugin)
        except KeyError as ex:
            logger.debug(ex)
            console = None

        if console:
            widget = PandoraInfoWidget(self)
            console.add_info_widget(widget)
            self.core.job.aggregator.add_result_listener(widget)

    def init_sample_reading(self):
        if self.disable_sample_reader:
            return

        create_default_path_watcher = False
        for pool in self.config_contents['pools']:
            answ = pool.get('gun').get('answlog', {})
            if not answ.get('enabled', True):
                continue
            path = answ.get('path')
            if path is not None:
                reader = SampleReader(os.path.abspath(path), self.core.artifacts_dir)
                self.sample_readers.append(reader)
                reader.start()
            else:
                create_default_path_watcher = True
        if create_default_path_watcher:
            watcher = SampleWatcher(
                os.path.curdir,
                'answ_*.log',
            )  # must be consistent with https://github.com/yandex/pandora/blob/3a8136874d8b0c388b88da1d9d3d483127fb8f15/lib/answlog/logger.go#L104
            self.sample_watcher = watcher
            watcher.start()

    def finish_sample_reading(self):
        if self.sample_watcher is not None:
            self.sample_watcher.stop()
        for r in self.sample_readers:
            r.stop()
            r.join()

    def start_test(self):
        args = [self.pandora_cmd] + (['-expvar'] if self.expvar else []) + [self.pandora_config_file]
        if self.affinity:
            self.core.__setup_affinity(self.affinity, args=args)
        self.start_time = time.time()
        self.process_stderr_file = self.core.mkstemp('.log', 'pandora_')
        self.core.add_artifact_file(self.process_stderr_file)
        self.process_stderr = open(self.process_stderr_file, 'w')
        control = os.pipe() if self.managed_expvar else None
        if control:
            args.insert(-1, f'-managed-expvar-fd={control[1]}')
        logger.info('Starting: %s', args)
        popen_options = {'stderr': self.process_stderr, 'stdout': self.process_stderr, 'close_fds': True}
        if control:
            popen_options['pass_fds'] = (control[1],)
        try:
            self.process = subprocess.Popen(args, **popen_options)
        except OSError:
            if control:
                os.close(control[0])
            logger.debug('Unable to start Pandora binary. Args: %s', args, exc_info=True)
            raise RuntimeError('Unable to start Pandora binary and/or file does not exist: %s' % args)
        finally:
            if control:
                os.close(control[1])
        self.output_event_reader = PandoraOutputReader(
            self.process_stderr_file,
            self.process,
            logger,
        )
        try:
            self.output_event_reader.start()
        except RuntimeError:
            logger.warning(
                'Unable to start Pandora output event reader; output remains in %s', self.process_stderr_file
            )
            self.output_event_reader = None
        if control:
            try:
                port = self._read_managed_port(control[0])
            except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                logger.warning(
                    'Pandora did not provide a usable managed expvar endpoint; expvar metrics are disabled for this test',
                    exc_info=True,
                )
                port = None
                if isinstance(exc, TimeoutError):
                    # A late child announcement must still have a reader for its write.
                    self._managed_control_fd = control[0]
            finally:
                if self._managed_control_fd != control[0]:
                    os.close(control[0])
            if port is None:
                self.get_stats_reader().disable_expvar()
            else:
                self.get_stats_reader().set_port(port)

    def is_test_finished(self):
        retcode = self.process.poll()
        if retcode is not None and retcode == 0:
            logger.info('Pandora subprocess done its work successfully and finished w/ retcode 0')
            self.output_finished.set()
            return retcode
        elif retcode is not None and retcode != 0:
            if self.output_event_reader is not None:
                self.output_event_reader.stop()
            if (self.output_event_reader is None or self.output_event_reader.failed) and not self._reported_crash_tail:
                self._reported_crash_tail = True
                logger.info('Pandora finished with retcode %s; last output from %s:', retcode, self.process_stderr_file)
                consumed_offset = (
                    self.output_event_reader.consumed_offset if self.output_event_reader is not None else 0
                )
                for logline in tail_lines_after(self.process_stderr_file, consumed_offset, 20):
                    logger.info(logline.strip('\n'), extra={'source': 'pandora'})
            else:
                logger.info('Pandora finished with retcode %s; full output is in %s', retcode, self.process_stderr_file)
            self.output_finished.set()
            with open(self.process_stderr_file) as stderr:
                for line in stderr:
                    if self.check_log_line_contains_error(line):
                        self.errors.append(line.strip())
            return abs(retcode)
        else:
            return -1

    @staticmethod
    def check_log_line_contains_error(line):
        return re.search('^panic:|ERROR|FATAL', line) is not None

    def end_test(self, retcode):
        if self.process and self.process.poll() is None:
            logger.warning('Terminating worker process with PID %s', self.process.pid)
            self.process.terminate()
            try:
                self.process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            if self.process_stderr:
                self.process_stderr.close()
        else:
            logger.info('Seems Pandora subprocess finished')
        self.output_finished.set()
        if self.output_event_reader is not None:
            self.output_event_reader.stop()
        if self._managed_control_fd is not None:
            os.close(self._managed_control_fd)
            self._managed_control_fd = None
        self.finish_sample_reading()
        return retcode


class _PhoutFinished:
    """
    Конец phout: генератор завершился или пишет уже файлы следующих стадий. Стадия закрывает свои файлы раньше,
    чем стартует следующая.
    """

    def __init__(self, output_finished, later_files):
        self.output_finished = output_finished
        self.later_files = later_files

    def is_set(self):
        return self.output_finished.is_set() or any(os.path.getsize(f) for f in self.later_files)


def check_idle_gaps(pool_number, schedule, max_wait):
    """
    Пауза ops: 0 дольше core.aggregator_max_wait между шагами с нагрузкой закрывает phout пула
    в агрегаторе, и всё после паузы пропадает из отчёта. Пауза в начале пула и в конце безопасна.
    """
    if isinstance(schedule, dict):
        schedule = [schedule]
    started, idle = False, 0
    for step in schedule or []:
        if not isinstance(step, dict):
            continue
        if is_idle_step(step):
            idle += expand_to_seconds(str(step.get('duration', 0)))
            continue
        if started and idle and idle > max_wait:
            raise RuntimeError(
                f'Pool #{pool_number}: ops 0 for {idle}s in the middle of the schedule is longer than '
                f'core.aggregator_max_wait ({max_wait}s), data after the pause would be lost. '
                f'Raise core.aggregator_max_wait above {idle} or shorten the pause.'
            )
        started, idle = True, 0


class PandoraInfoWidget(AbstractInfoWidget):
    '''Right panel widget'''

    def __init__(self, pandora):
        AbstractInfoWidget.__init__(self)
        self.krutilka = ConsoleScreen.krutilka()
        self.owner = pandora
        self.reqps = 0
        self.active = 0

    def get_index(self):
        return 0

    def on_aggregated_data(self, data, stats):
        self.reqps = stats['metrics']['reqps']
        self.active = stats['metrics']['instances']

    def render(self, screen):
        text = ' Pandora Test %s' % next(self.krutilka)
        space = screen.right_panel_width - len(text) - 1
        left_spaces = space // 2
        right_spaces = space // 2

        dur_seconds = int(time.time()) - int(self.owner.start_time)
        duration = str(datetime.timedelta(seconds=dur_seconds))

        template = (
            screen.markup.BG_BROWN + '~' * left_spaces + text + ' ' + '~' * right_spaces + screen.markup.RESET + '\n'
        )
        template += 'Command Line: %s\n'
        template += '    Duration: %s\n'
        template += '  Requests/s: %s\n'
        template += ' Active reqs: %s\n'
        template += '      Target: %s\n'
        template += '    Schedule: \n%s\n'
        data = (
            self.owner.pandora_cmd,
            duration,
            self.reqps,
            self.active,
            self.owner.address,
            yaml.dump(self.owner.schedule),
        )

        return template % data
