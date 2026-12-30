import pytest

from yandextank.plugins.Pandora.stages import is_idle_step, pool_stages

POOL = {'id': 'pool'}


@pytest.mark.parametrize(
    'config, stages',
    [
        ({'pools_as_stages': True, 'pools': [POOL, POOL, POOL]}, [[0], [1], [2]]),
        ({'pools_as_stages': True, 'pools': [POOL]}, [[0]]),
        ({'pools_as_stages': False, 'pools': [POOL, POOL, POOL]}, [[0, 1, 2]]),
        ({'pools_as_stages': None, 'pools': [POOL, POOL]}, [[0, 1]]),
        # Небулевы значения отклоняет сама Pandora на старте.
        ({'pools_as_stages': '${env:STAGES}', 'pools': [POOL, POOL]}, [[0, 1]]),
        ({'pools': [POOL, POOL]}, [[0, 1]]),
        ({'pools': [POOL]}, [[0]]),
        ({'pools_as_stages': True, 'pools': []}, []),
        ({'pools_as_stages': True, 'pools': None}, []),
        ({'pools': []}, []),
        ({}, []),
    ],
)
def test_pool_stages(config, stages):
    assert pool_stages(config) == stages


@pytest.mark.parametrize(
    'step, idle',
    [
        ({'type': 'const', 'ops': 0, 'duration': '30s'}, True),
        ({'type': 'const', 'ops': 5, 'duration': '30s'}, False),
        ({'type': 'line', 'from': 0, 'to': 0, 'duration': '30s'}, True),
        ({'type': 'line', 'from': 0, 'to': 10, 'duration': '30s'}, False),
        ({'type': 'line', 'from': 10, 'to': 0, 'duration': '30s'}, False),
        ({'type': 'step', 'from': 0, 'to': 0, 'step': 5, 'duration': '30s'}, True),
        ({'type': 'step', 'from': 0, 'to': 10, 'step': 5, 'duration': '30s'}, False),
        ({'type': 'once', 'times': 1}, False),
    ],
)
def test_is_idle_step(step, idle):
    assert is_idle_step(step) is idle
