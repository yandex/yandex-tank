def pool_stages(config_content: dict) -> list[list[int]]:
    """
    Номера пулов по стадиям в порядке выполнения: [[0], [1], ...], если pools_as_stages is True, иначе [[0, 1, ...]].
    Без пулов — []. О ключе pools_as_stages в танке знает только эта функция.
    """
    pools = list(range(len(config_content.get('pools') or [])))
    if config_content.get('pools_as_stages') is True:
        return [[pool] for pool in pools]
    return [pools] if pools else []


def is_idle_step(step: dict) -> bool:
    """Отрезок rps без нагрузки: const с ops 0, line и step от 0 до 0."""
    if step.get('type') == 'const':
        return not step.get('ops')
    if step.get('type') in ('line', 'step'):
        return not step.get('from') and not step.get('to')
    return False
