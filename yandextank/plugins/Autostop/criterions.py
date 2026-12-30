import copy
import json
import logging
import re
import time

from yandextank.common.util import expand_to_seconds, expand_to_milliseconds
from ...common.interfaces import AbstractCriterion
from ..Phantom import Plugin as PhantomPlugin
from ..Pandora import Plugin as PandoraPlugin
from ..Pandora.stages import pool_stages

logger = logging.getLogger(__name__)


class AvgTimeCriterion(AbstractCriterion):
    """average response time criterion"""

    @staticmethod
    def get_type_string():
        return 'time'

    def __init__(self, autostop, param_str):
        AbstractCriterion.__init__(self)
        self.seconds_count = 0
        params = param_str.split(',')
        self.rt_limit = expand_to_milliseconds(params[0])
        self.seconds_limit = expand_to_seconds(params[1])
        self.autostop = autostop
        self.tag = params[2].strip() if len(params) == 3 else None

    def notify(self, data, stat):
        rt_total, requests_number = self.parse_data(data)
        if not requests_number:
            # Секунда без запросов — штатная пауза в схеме нагрузки, а не нарушение:
            # среднее считать не из чего, и копить счётчик нельзя. Раньше здесь было
            # деление на ноль, и исключение уносило поток автостопа целиком (LOAD-3696).
            self.seconds_count = 0
            return False
        rt_actual = rt_total / 1000.0 / requests_number

        if rt_actual > self.rt_limit:
            if not self.seconds_count:
                self.cause_second = (data, stat)

            logger.debug(self.explain())

            self.seconds_count += 1
            self.autostop.add_counting(self)
            if self.seconds_count >= self.seconds_limit:
                return True
        else:
            self.seconds_count = 0

        return False

    def parse_data(self, data):
        requests_number = data["overall"]["interval_real"]["len"]
        # Parse data for specific tag if it is present
        if self.tag:
            if data["tagged"].get(self.tag):
                rt_total = data["tagged"][self.tag]["interval_real"]["total"]
                requests_number = data["tagged"][self.tag]["interval_real"]["len"]
            # rt_total=0 if current tag differs from selected one
            else:
                rt_total = 0
        # Parse data for overall
        else:
            rt_total = data["overall"]["interval_real"]["total"]
        return rt_total, requests_number

    def get_rc(self):
        return self.RC_TIME

    def explain(self):
        items = self.get_criterion_parameters()
        explanation = "Average response time higher than %(limit)sms for %(seconds_count)ss" % items
        if self.tag:
            explanation = explanation + " for tag %(tag)s" % items
        return explanation

    def get_criterion_parameters(self):
        parameters = {
            'limit': self.rt_limit,
            'seconds_count': self.seconds_count,
            'seconds_limit': self.seconds_limit,
            'tag': self.tag,
        }
        return parameters

    def widget_explain(self):
        items = self.get_criterion_parameters()
        return (
            "Avg Time >%(limit)sms for %(seconds_count)s/%(seconds_limit)ss" % items,
            float(self.seconds_count) / self.seconds_limit,
        )


class HTTPCodesCriterion(AbstractCriterion):
    """HTTP codes criterion"""

    @staticmethod
    def get_type_string():
        return 'http'

    def __init__(self, autostop, param_str):
        AbstractCriterion.__init__(self)
        self.seconds_count = 0
        params = param_str.split(',')
        self.codes_mask = params[0].strip().lower()
        self.codes_regex = re.compile(self.codes_mask.replace("x", '.'))
        self.autostop = autostop

        level_str = params[1].strip()
        if level_str[-1:] == '%':
            self.level = float(level_str[:-1]) / 100
            self.is_relative = True
        else:
            self.level = int(level_str)
            self.is_relative = False
        self.seconds_limit = expand_to_seconds(params[2])
        self.tag = params[3].strip() if len(params) == 4 else None

    def notify(self, data, stat):
        matched_responses, total_responses = self.parse_data(data)
        if self.is_relative:
            if total_responses:
                matched_responses = float(matched_responses) / total_responses
            else:
                matched_responses = 0

        logger.debug("HTTP codes matching mask %s: %s/%s", self.codes_mask, matched_responses, self.level)

        if matched_responses >= self.level:
            if not self.seconds_count:
                self.cause_second = (data, stat)

            logger.debug(self.explain())

            self.seconds_count += 1
            self.autostop.add_counting(self)
            if self.seconds_count >= self.seconds_limit:
                return True
        else:
            self.seconds_count = 0

        return False

    def parse_data(self, data):
        # Parse data for specific tag
        if self.tag:
            if data["tagged"].get(self.tag):
                total_responses = data["tagged"][self.tag]["interval_real"]["len"]
                matched_responses = self.count_matched_codes(
                    self.codes_regex, data["tagged"][self.tag]["proto_code"]["count"]
                )
            # matched_responses=0 if current tag differs from selected one
            else:
                matched_responses = 0
                total_responses = data["overall"]["interval_real"]["len"]
        # Parse data for overall
        else:
            matched_responses = self.count_matched_codes(self.codes_regex, data["overall"]["proto_code"]["count"])
            total_responses = data["overall"]["interval_real"]["len"]
        return matched_responses, total_responses

    def get_rc(self):
        return self.RC_HTTP

    def get_level_str(self):
        """format level str"""
        if self.is_relative:
            level_str = str(100 * self.level) + "%"
        else:
            level_str = self.level
        return level_str

    def explain(self):
        items = self.get_criterion_parameters()
        explanation = "%(code)s codes count higher than %(level)s for %(seconds_count)ss" % items
        if self.tag:
            explanation = explanation + " for tag %(tag)s" % items
        return explanation

    def get_criterion_parameters(self):
        parameters = {
            'code': self.codes_mask,
            'level': self.get_level_str(),
            'seconds_count': self.seconds_count,
            'seconds_limit': self.seconds_limit,
            'tag': self.tag,
        }
        return parameters

    def widget_explain(self):
        items = self.get_criterion_parameters()
        return (
            "HTTP %(code)s>%(level)s for %(seconds_count)s/%(seconds_limit)ss" % items,
            float(self.seconds_count) / self.seconds_limit,
        )


class NetCodesCriterion(AbstractCriterion):
    """Net codes criterion"""

    @staticmethod
    def get_type_string():
        return 'net'

    def __init__(self, autostop, param_str):
        AbstractCriterion.__init__(self)
        self.seconds_count = 0
        params = param_str.split(',')
        self.codes_mask = params[0].strip().lower()
        self.codes_regex = re.compile(self.codes_mask.replace("x", '.'))
        self.autostop = autostop

        level_str = params[1].strip()
        if level_str[-1:] == '%':
            self.level = float(level_str[:-1]) / 100
            self.is_relative = True
        else:
            self.level = int(level_str)
            self.is_relative = False
        self.seconds_limit = expand_to_seconds(params[2])
        self.tag = params[3].strip() if len(params) == 4 else None

    def notify(self, data, stat):
        matched_responses, total_responses = self.parse_data(data)
        if self.is_relative:
            if total_responses:
                matched_responses = float(matched_responses) / total_responses
            else:
                matched_responses = 0

        logger.debug("Net codes matching mask %s: %s/%s", self.codes_mask, matched_responses, self.level)

        if matched_responses >= self.level:
            if not self.seconds_count:
                self.cause_second = (data, stat)

            logger.debug(self.explain())

            self.seconds_count += 1
            self.autostop.add_counting(self)
            if self.seconds_count >= self.seconds_limit:
                return True
        else:
            self.seconds_count = 0

        return False

    @staticmethod
    def without_success_code(code_count):
        """Убирает успешный net-код 0 из счёта ошибок.

        Агрегатор отдаёт коды и строкой, и числом, а отбрасывался только '0' —
        целый ноль попадал в ошибки и мог оборвать здоровую стрельбу (LOAD-3696).
        """
        codes = copy.deepcopy(code_count)
        codes.pop('0', None)
        codes.pop(0, None)
        return codes

    def parse_data(self, data):
        # Count data for specific tag if it's present
        if self.tag:
            if data["tagged"].get(self.tag):
                total_responses = data["tagged"][self.tag]["interval_real"]["len"]
                code_count = data["tagged"][self.tag]["net_code"]["count"]
                codes = self.without_success_code(code_count)
                matched_responses = self.count_matched_codes(self.codes_regex, codes)
            # matched_responses=0 if current tag differs from selected one
            else:
                matched_responses = 0
                total_responses = data["overall"]["interval_real"]["len"]
        # Count data for overall
        else:
            code_count = data["overall"]["net_code"]["count"]
            total_responses = data["overall"]["interval_real"]["len"]
            codes = self.without_success_code(code_count)
            matched_responses = self.count_matched_codes(self.codes_regex, codes)
        return matched_responses, total_responses

    def get_rc(self):
        return self.RC_NET

    def get_level_str(self):
        """format level str"""
        if self.is_relative:
            level_str = str(100 * self.level) + "%"
        else:
            level_str = self.level
        return level_str

    def explain(self):
        items = self.get_criterion_parameters()
        explanation = "%(code)s net codes count higher than %(level)s for %(seconds_count)ss" % items
        if self.tag:
            explanation = explanation + " for tag %(tag)s" % items
        return explanation

    def get_criterion_parameters(self):
        parameters = {
            'code': self.codes_mask,
            'level': self.get_level_str(),
            'seconds_count': self.seconds_count,
            'seconds_limit': self.seconds_limit,
            'tag': self.tag,
        }
        return parameters

    def widget_explain(self):
        items = self.get_criterion_parameters()
        return (
            "Net %(code)s>%(level)s for %(seconds_count)s/%(seconds_limit)ss" % items,
            float(self.seconds_count) / self.seconds_limit,
        )


class QuantileCriterion(AbstractCriterion):
    """quantile criterion"""

    @staticmethod
    def get_type_string():
        return 'quantile'

    def __init__(self, autostop, param_str):
        AbstractCriterion.__init__(self)
        self.seconds_count = 0
        params = param_str.split(',')
        self.quantile = float(params[0])
        self.rt_limit = expand_to_milliseconds(params[1])
        self.seconds_limit = expand_to_seconds(params[2])
        self.autostop = autostop
        self.tag = params[3].strip() if len(params) == 4 else None

    def notify(self, data, stat):
        quantiles = self.parse_data(data)
        logger.debug('Autostop quantiles for ts %s: %s', data['ts'], quantiles)
        if self.quantile not in quantiles.keys():
            logger.warning("No quantile %s in %s", self.quantile, quantiles)
        if self.quantile in quantiles.keys() and quantiles[self.quantile] / 1000.0 > self.rt_limit:
            if not self.seconds_count:
                self.cause_second = (data, stat)

            self.seconds_count += 1
            logger.debug(self.explain())
            self.autostop.add_counting(self)
            if self.seconds_count >= self.seconds_limit:
                return True
        else:
            self.seconds_count = 0

        return False

    def parse_data(self, data):
        # Перечень квантилей берётся из того же места, откуда значения: раньше значения
        # читались из тега, а ключи из overall, и при разных наборах zip сдвигал их —
        # критерий сравнивал с лимитом чужое число (LOAD-3696).
        if self.tag:
            # пусто, если в отсчёте нет данных по выбранному тегу
            quantiles_data = (data["tagged"].get(self.tag) or {}).get("interval_real", {}).get("q")
        else:
            quantiles_data = data["overall"]["interval_real"].get("q")
        if not quantiles_data:
            return {}
        return dict(zip(quantiles_data["q"], quantiles_data["value"]))

    def get_rc(self):
        return self.RC_TIME

    def explain(self):
        items = self.get_criterion_parameters()
        explanation = "Percentile %(percentile)s higher than %(limit)sms for %(seconds_count)ss" % items
        if self.tag:
            explanation = explanation + " for tag %(tag)s" % items
        return explanation

    def get_criterion_parameters(self):
        parameters = {
            'percentile': self.quantile,
            'limit': self.rt_limit,
            'seconds_count': self.seconds_count,
            'seconds_limit': self.seconds_limit,
            'tag': self.tag,
        }
        return parameters

    def widget_explain(self):
        items = self.get_criterion_parameters()
        return (
            "%(percentile)s%% >%(limit)sms for %(seconds_count)s/%(seconds_limit)ss" % items,
            float(self.seconds_count) / self.seconds_limit,
        )


class SteadyCumulativeQuantilesCriterion(AbstractCriterion):
    """quantile criterion"""

    @staticmethod
    def get_type_string():
        return 'steady_cumulative'

    def __init__(self, autostop, param_str):
        raise NotImplementedError
        AbstractCriterion.__init__(self)
        self.seconds_count = 0
        self.quantile_hash = ""
        self.seconds_limit = expand_to_seconds(param_str.split(',')[0])
        self.autostop = autostop

    def notify(self, data, stat):
        quantiles = dict(zip(data["overall"]["q"]["q"], data["overall"]["q"]["values"]))
        quantile_hash = json.dumps(quantiles)
        logging.debug("Cumulative quantiles hash: %s", quantile_hash)
        if self.quantile_hash == quantile_hash:
            if not self.seconds_count:
                self.cause_second = (data, stat)

            logger.debug(self.explain())

            self.seconds_count += 1
            self.autostop.add_counting(self)
            if self.seconds_count >= self.seconds_limit:
                return True
        else:
            self.seconds_count = 0

        self.quantile_hash = quantile_hash
        return False

    def get_rc(self):
        return self.RC_STEADY

    def explain(self):
        return "Cumulative percentiles are steady for %ss" % self.seconds_count

    def widget_explain(self):
        items = (self.seconds_count, self.seconds_limit)
        return "Steady for %s/%ss" % items, float(self.seconds_count) / self.seconds_limit


class TimeLimitCriterion(AbstractCriterion):
    """time limit criterion"""

    @staticmethod
    def get_type_string():
        return 'limit'

    def __init__(self, autostop, param_str):
        AbstractCriterion.__init__(self)
        self.start_time = time.time()
        self.end_time = time.time()
        self.time_limit = expand_to_seconds(param_str)

    def notify(self, data, stat):
        self.end_time = time.time()
        return (self.end_time - self.start_time) > self.time_limit

    def get_rc(self):
        return self.RC_TIME

    def explain(self):
        return "Test time elapsed. Limit: %(limit)ss" % self.get_criterion_parameters()

    def get_criterion_parameters(self):
        parameters = {'limit': self.time_limit, 'actual': self.end_time - self.start_time}
        return parameters

    def widget_explain(self):
        return (
            "Time limit: %(limit)ss, actual time: %(actual)ss" % self.get_criterion_parameters(),
            (self.end_time - self.start_time) / self.time_limit,
        )


class UsedInstancesCriterion(AbstractCriterion):
    """
    Autostop criterion, based on active instances count
    """

    @staticmethod
    def get_type_string():
        return 'instances'

    def __init__(self, autostop, param_str):
        AbstractCriterion.__init__(self)
        self.seconds_count = 0
        self.autostop = autostop
        self.threads_limit = 0

        level_str = param_str.split(',')[0].strip()
        if level_str[-1:] == '%':
            self.level = float(level_str[:-1]) / 100
            self.is_relative = True
        else:
            self.level = int(level_str)
            self.is_relative = False
        self.seconds_limit = expand_to_seconds(param_str.split(',')[1])

        if self.autostop.core.get_option('phantom', 'enabled', False):
            phantom = autostop.core.get_plugin_of_type(PhantomPlugin)
            info = phantom.get_info()
            if info:
                self.threads_limit = info.instances
            if not self.threads_limit:
                raise ValueError("Cannot create 'instances' criterion" " with zero instances limit")
        elif self.autostop.core.get_option('pandora', 'enabled', False):
            config = autostop.core.get_plugin_of_type(PandoraPlugin).config_contents
            pool_instances = []
            for pool in config["pools"]:
                if pool["startup"]["type"] == "once":
                    pool_instances.append(pool["startup"]["times"])
                else:
                    raise ValueError("Cannot create 'instances' criterion" " startup type must be 'once'")
            self.threads_limit = max(
                (sum(pool_instances[n] for n in stage) for stage in pool_stages(config)), default=0
            )
        else:
            raise ValueError(
                "Cannot create relative 'instances' criterion" " either phantom or pandora must be enabled"
            )

    def notify(self, data, stat):
        threads = stat["metrics"]["instances"]
        if self.is_relative:
            threads = float(threads) / self.threads_limit
        if threads > self.level:
            if not self.seconds_count:
                self.cause_second = (data, stat)

            logger.debug(self.explain())

            self.seconds_count += 1
            self.autostop.add_counting(self)
            if self.seconds_count >= self.seconds_limit:
                return True
        else:
            self.seconds_count = 0

        return False

    def get_rc(self):
        return self.RC_INSTANCE

    def get_level_str(self):
        """
        String value for instances level
        """
        if self.is_relative:
            level_str = str(100 * self.level) + "%"
        else:
            level_str = self.level
        return level_str

    def explain(self):
        items = (self.get_level_str(), self.seconds_count)
        return "Testing threads (instances) utilization higher than %s for %ss" % items

    def widget_explain(self):
        items = (self.get_level_str(), self.seconds_count, self.seconds_limit)
        return "Instances >%s for %s/%ss" % items, float(self.seconds_count) / self.seconds_limit
