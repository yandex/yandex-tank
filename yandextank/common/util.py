import collections.abc
import functools
import inspect
import io
import os
import socket
import shutil

import subprocess
import time
import traceback
from typing import List, Optional

import http.client
import logging
import errno
import re

import psutil

import pathlib

from retrying import retry

try:
    from library.python import resource as rs

    pip = False
except ImportError:
    pip = True

logger = logging.getLogger(__name__)


def read_resource(path, file_open_mode='r'):
    if not pip and path in rs.iterkeys(prefix='resfs/file/load/projects/yandex-tank/'):
        return rs.find(path).decode('utf8')
    else:
        with open(path, file_open_mode) as f:
            return f.read()


class SecuredShell(object):
    valid_key: str | None = None

    def __init__(
        self, host, port, username, command_timeout=30, file_timeout=300, protocol_timeout=15, ssh_key_path=None
    ):
        self.username = username
        self.connection_address = host
        self.port = port
        self._command_timeout = command_timeout
        self._file_timeout = file_timeout
        self._protocol_timeout = protocol_timeout
        self.key_filename = get_ssh_key_filenames(ssh_key_path=ssh_key_path) or None
        self.default_key_filename = get_ssh_key_filenames(ssh_key_path='~/.ssh/') or []

    def _pick_ssh_key(self):
        key_filename = self.default_key_filename
        if self.key_filename is not None:
            key_filename = self.key_filename
        for filename in key_filename:
            _, _, exit_code = self.execute(
                cmd='exit',
                ssh_opts=[
                    '-i',
                    filename,
                    *self._make_ssh_opts(),
                ],
            )
            if not exit_code:
                return filename
        logger.info('Could not find appropriate file with ssh key')
        return None

    @staticmethod
    def popen(cmd):
        env = os.environ.copy()
        return subprocess.Popen(
            cmd,
            shell=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

    @staticmethod
    def check_executable_present(util: str):
        def wrapper(func):
            def inner_wrapper(*args, **kwargs):
                executable_exists = shutil.which(util)
                if executable_exists is None:
                    raise FileNotFoundError(
                        f'{util} executable should be installed to call {func.__name__} on SecureShell'
                    )
                return func(*args, **kwargs)

            return inner_wrapper

        return wrapper

    def _make_ssh_opts(self, util: str = 'ssh'):
        port_flag = '-p' if util == 'ssh' else '-P'
        ssh_opts = [
            port_flag,
            str(self.port),
            '-o',
            f'ConnectTimeout={self._protocol_timeout}',
            '-o',
            f'ServerAliveInterval={(self._protocol_timeout + 2) // 3}',
            '-o',
            'ServerAliveCountMax=3',
            '-o',
            'StrictHostKeyChecking=no',
            '-o',
            'BatchMode=yes',
        ]
        if self.username:
            ssh_opts += ['-o', f'user="{self.username}"']
        if self.valid_key is not None:
            ssh_opts = ['-i', self.valid_key] + ssh_opts
        return ssh_opts

    def _safe_communicate(
        self,
        process: subprocess.Popen,
        timeout: float,
        error_message: str,
    ) -> tuple[bytes, bytes, int]:
        outs, errs, exit_code = b'', b'', 0
        try:
            outs, errs = process.communicate(timeout=timeout)
            exit_code = process.returncode
        except subprocess.TimeoutExpired:
            process.kill()
            logger.error(error_message)
            exit_code = 1
        return outs, errs, exit_code

    def ensure_connection(self):
        self.valid_key = self._pick_ssh_key()
        _, stderr, exit_code = self.execute(cmd='exit')
        if exit_code:
            stderr = stderr or 'Unhandled error.'
            raise ConnectionError(f'Some error occurred in attempt to establish SSH connection: {stderr}')

    @check_executable_present('scp')
    def send_file(self, local_path: str, remote_path: str):
        ssh_opts = self._make_ssh_opts(util='scp')
        full_remote_path = f'{self.connection_address}:{remote_path}'

        cmd = ['scp'] + ssh_opts + [local_path, full_remote_path]
        logger.info('Sending from [%s] to %s:[%s]', local_path, self.connection_address, remote_path)
        process = self.popen(' '.join(cmd))
        _, stderr, exit_code = self._safe_communicate(
            process,
            self._file_timeout,
            f'Timeout while trying to send file from {local_path} to {self.connection_address}:{remote_path}',
        )
        if exit_code:
            raise ConnectionError(f'Some error occurred in attempt to send file: {stderr}')

    @check_executable_present('scp')
    def get_file(self, remote_path: str, local_path: str):
        ssh_opts = self._make_ssh_opts(util='scp')
        full_remote_path = f'{self.connection_address}:{remote_path}'

        cmd = ['scp'] + ssh_opts + [full_remote_path, local_path]
        logger.info('Receiving from %s:[%s] to [%s]', self.connection_address, remote_path, local_path)
        process = self.popen(' '.join(cmd))
        _, stderr, exit_code = self._safe_communicate(
            process,
            self._file_timeout,
            f'Timeout while trying to get file from {self.connection_address}:{remote_path} to {local_path}',
        )
        if exit_code:
            raise ConnectionError(f'Some error occurred in attempt to get file: {stderr}')

    @check_executable_present('ssh')
    def execute(self, cmd: str, ssh_opts: Optional[List[str]] = None):
        ssh_opts = ssh_opts or self._make_ssh_opts()
        ssh_cmd = ['ssh'] + ssh_opts + [self.connection_address, cmd]

        logger.info('Executing: %s', ssh_cmd)
        process = self.popen(' '.join(ssh_cmd))
        stdout, stderr, exit_code = self._safe_communicate(
            process, self._command_timeout, f'Timeout while trying to execute command {ssh_cmd}'
        )

        stdout = stdout.decode('utf-8')
        stderr = stderr.decode('utf-8')

        if exit_code:
            logger.error(f'Failed to execute command with exit code {exit_code}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}')
        return stdout, stderr, exit_code

    @check_executable_present('ssh')
    def execute_without_communicate(self, cmd: str):
        ssh_opts = self._make_ssh_opts()
        ssh_cmd = ['ssh'] + ssh_opts + [self.connection_address, cmd]
        return self.popen(' '.join(ssh_cmd))

    def rm_r(self, path: str):
        if not path or path == '/':
            raise ValueError('Directory is empty or root directory')
        return self.execute(f'rm -rf {path}')

    def async_session(self, cmd: str):
        return Session(self, cmd)


class Session:
    def __init__(self, client: SecuredShell, cmd: str):
        self.client = client
        self.process = self.client.execute_without_communicate(cmd)
        self._exit_status: int | None = None
        self.stdout = self.process.stdout
        os.set_blocking(self.stdout.fileno(), False)

    def send(self, data):
        if not self.is_finished() and self.process.stdin:
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def read_maybe(self):
        output = self.stdout.read(4096)
        if output:
            return output.decode('utf-8')
        return None

    def is_finished(self):
        return self.exit_status() is not None

    def exit_status(self):
        if self._exit_status is None:
            self._exit_status = self.process.poll()
        return self._exit_status

    def close(self, timeout=10):
        try:
            self.process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning('Process has not been ended until timeout expired')
            self.process.kill()
        self.exit_status()


# HTTP codes
HTTP = http.client.responses

# Extended list of HTTP status codes(WEBdav etc.)
# HTTP://en.wikipedia.org/wiki/List_of_HTTP_status_codes
WEBDAV = {
    102: 'Processing',
    103: 'Checkpoint',
    122: 'Request-URI too long',
    207: 'Multi-Status',
    226: 'IM Used',
    308: 'Resume Incomplete',
    418: 'I\'m a teapot',
    422: 'Unprocessable Entity',
    423: 'Locked',
    424: 'Failed Dependency',
    425: 'Unordered Collection',
    426: 'Upgrade Required',
    444: 'No Response',
    449: 'Retry With',
    450: 'Blocked by Windows Parental Controls',
    499: 'Client Closed Request',
    506: 'Variant Also Negotiates',
    507: 'Insufficient Storage',
    509: 'Bandwidth Limit Exceeded',
    510: 'Not Extended',
    598: 'network read timeout error',
    599: 'network connect timeout error',
    999: 'Common Failure',
}
HTTP.update(WEBDAV)

# NET codes
NET = {
    0: "Success",
    1: "Operation not permitted",
    2: "No such file or directory",
    3: "No such process",
    4: "Interrupted system call",
    5: "Input/output error",
    6: "No such device or address",
    7: "Argument list too long",
    8: "Exec format error",
    9: "Bad file descriptor",
    10: "No child processes",
    11: "Resource temporarily unavailable",
    12: "Cannot allocate memory",
    13: "Permission denied",
    14: "Bad address",
    15: "Block device required",
    16: "Device or resource busy",
    17: "File exists",
    18: "Invalid cross-device link",
    19: "No such device",
    20: "Not a directory",
    21: "Is a directory",
    22: "Invalid argument",
    23: "Too many open files in system",
    24: "Too many open files",
    25: "Inappropriate ioctl for device",
    26: "Text file busy",
    27: "File too large",
    28: "No space left on device",
    29: "Illegal seek",
    30: "Read-only file system",
    31: "Too many links",
    32: "Broken pipe",
    33: "Numerical argument out of domain",
    34: "Numerical result out of range",
    35: "Resource deadlock avoided",
    36: "File name too long",
    37: "No locks available",
    38: "Function not implemented",
    39: "Directory not empty",
    40: "Too many levels of symbolic links",
    41: "Unknown error 41",
    42: "No message of desired type",
    43: "Identifier removed",
    44: "Channel number out of range",
    45: "Level 2 not synchronized",
    46: "Level 3 halted",
    47: "Level 3 reset",
    48: "Link number out of range",
    49: "Protocol driver not attached",
    50: "No CSI structure available",
    51: "Level 2 halted",
    52: "Invalid exchange",
    53: "Invalid request descriptor",
    54: "Exchange full",
    55: "No anode",
    56: "Invalid request code",
    57: "Invalid slot",
    58: "Unknown error 58",
    59: "Bad font file format",
    60: "Device not a stream",
    61: "No data available",
    62: "Timer expired",
    63: "Out of streams resources",
    64: "Machine is not on the network",
    65: "Package not installed",
    66: "Object is remote",
    67: "Link has been severed",
    68: "Advertise error",
    69: "Srmount error",
    70: "Communication error on send",
    71: "Protocol error",
    72: "Multihop attempted",
    73: "RFS specific error",
    74: "Bad message",
    75: "Value too large for defined data type",
    76: "Name not unique on network",
    77: "File descriptor in bad state",
    78: "Remote address changed",
    79: "Can not access a needed shared library",
    80: "Accessing a corrupted shared library",
    81: ".lib section in a.out corrupted",
    82: "Attempting to link in too many shared libraries",
    83: "Cannot exec a shared library directly",
    84: "Invalid or incomplete multibyte or wide character",
    85: "Interrupted system call should be restarted",
    86: "Streams pipe error",
    87: "Too many users",
    88: "Socket operation on non-socket",
    89: "Destination address required",
    90: "Message too long",
    91: "Protocol wrong type for socket",
    92: "Protocol not available",
    93: "Protocol not supported",
    94: "Socket type not supported",
    95: "Operation not supported",
    96: "Protocol family not supported",
    97: "Address family not supported by protocol",
    98: "Address already in use",
    99: "Cannot assign requested address",
    100: "Network is down",
    101: "Network is unreachable",
    102: "Network dropped connection on reset",
    103: "Software caused connection abort",
    104: "Connection reset by peer",
    105: "No buffer space available",
    106: "Transport endpoint is already connected",
    107: "Transport endpoint is not connected",
    108: "Cannot send after transport endpoint shutdown",
    109: "Too many references: cannot splice",
    110: "Connection timed out",
    111: "Connection refused",
    112: "Host is down",
    113: "No route to host",
    114: "Operation already in progress",
    115: "Operation now in progress",
    116: "Stale NFS file handle",
    117: "Structure needs cleaning",
    118: "Not a XENIX named type file",
    119: "No XENIX semaphores available",
    120: "Is a named type file",
    121: "Remote I/O error",
    122: "Disk quota exceeded",
    123: "No medium found",
    124: "Wrong medium type",
    125: "Operation canceled",
    126: "Required key not available",
    127: "Key has expired",
    128: "Key has been revoked",
    129: "Key was rejected by service",
    130: "Owner died",
    131: "State not recoverable",
    999: 'Common Failure',
}


def expand_to_milliseconds(str_time):
    """
    converts 1d2s into milliseconds
    """
    return expand_time(str_time, 'ms', 1000)


def expand_to_seconds(str_time):
    """
    converts 1d2s into seconds

    Результат целый, поэтому всё короче секунды здесь схлопывается в ноль:
    expand_to_seconds('500ms') == 0. Для интервалов опроса и таймаутов, где
    субсекунда осмысленна, берите expand_to_milliseconds.
    """
    return expand_time(str_time, 's', 1)


def expand_time(str_time, default_unit='s', multiplier=1):
    """
    helper for above functions
    """
    # Дробная часть обязана попадать в число целиком: regex без точки разбирал '1.5m'
    # как два токена, 1s и 5m, и выдавал 301 секунду вместо 90 (LOAD-3696).
    parser = re.compile(r'(\d+(?:\.\d+)?)([a-zA-Z]*)')
    parts = parser.findall(str_time)
    if not parts and str_time.strip():
        # Строка есть, а чисел в ней нет: раньше тихо возвращался ноль, то есть
        # опечатка в конфиге превращалась в нулевой таймаут.
        raise ValueError("String contains no duration: %s" % str_time)
    if '-' in str_time:
        # Минус не входит в regex, поэтому '-1' разбирался как '1': отрицательная
        # длительность молча становилась положительной.
        raise ValueError("Negative duration is not allowed: %s" % str_time)
    result = 0.0
    for value, unit in parts:
        value = float(value)
        unit = unit.lower()
        if unit == '':
            unit = default_unit

        if unit == 'ms':
            result += value * 0.001
            continue
        elif unit == 's':
            result += value
            continue
        elif unit == 'm':
            result += value * 60
            continue
        elif unit == 'h':
            result += value * 60 * 60
            continue
        elif unit == 'd':
            result += value * 60 * 60 * 24
            continue
        elif unit == 'w':
            result += value * 60 * 60 * 24 * 7
            continue
        else:
            raise ValueError("String contains unsupported unit %s: %s" % (unit, str_time))
    # Округление до 6 знаков снимает шум float: иначе 2.01*1000 = 2009.999… и int() даёт 2009
    return int(round(result * multiplier, 6))


def pid_exists(pid):
    """Check whether pid exists in the current process table."""
    if pid < 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        logging.debug("No process[%s]: %s", exc.errno, exc)
        return exc.errno == errno.EPERM
    else:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE


def pairs(lst):
    """
    Iterate over pairs in the list
    """
    return zip(lst[::2], lst[1::2])


class AddressWizard:
    def __init__(self):
        self.lookup_fn = socket.getaddrinfo
        self.socket_class = socket.socket

    def resolve(self, address_str, do_test=False, explicit_port=False):
        """

        :param address_str:
        :return: tuple of boolean, string, int - isIPv6, resolved_ip, port (may be null), extracted_address
        """

        if not address_str:
            raise RuntimeError("Mandatory option was not specified: address")

        logger.debug("Trying to resolve address string: %s", address_str)

        port = None

        braceport_re = re.compile(
            r"""
            ^
            \[           # opening brace
            \s?          # space sym?
            (\S+)        # address - string
            \s?          # space sym?
            \]           # closing brace
            :            # port separator
            \s?          # space sym?
            (\d+)        # port
            $
        """,
            re.X,
        )
        braceonly_re = re.compile(
            r"""
            ^
            \[           # opening brace
            \s?          # space sym?
            (\S+)        # address - string
            \s?          # space sym?
            \]           # closing brace
            $
        """,
            re.X,
        )

        if braceport_re.match(address_str):
            logger.debug("Braces and port present")
            match = braceport_re.match(address_str)
            logger.debug("Match: %s %s ", match.group(1), match.group(2))
            address_str, port = match.group(1), match.group(2)
        elif braceonly_re.match(address_str):
            logger.debug("Braces only present")
            match = braceonly_re.match(address_str)
            logger.debug("Match: %s", match.group(1))
            address_str = match.group(1)
        else:
            logger.debug("Parsing port")
            parts = address_str.split(":")
            if len(parts) <= 2:  # otherwise it is v6 address
                address_str = parts[0]
                if len(parts) == 2:
                    port = int(parts[1])
        if port is not None:
            port = int(port)
        address_str = address_str.strip()
        try:
            resolved = self.lookup_fn(address_str, port)
            logger.debug("Lookup result: %s", resolved)
        except Exception:
            logger.debug("Exception trying to resolve hostname %s :", address_str, exc_info=True)
            raise

        for family, socktype, proto, canonname, sockaddr in resolved:
            is_v6 = family == socket.AF_INET6
            parsed_ip, port = sockaddr[0], sockaddr[1]

            if explicit_port:
                logger.warning("Using phantom.port option is deprecated. Use phantom.address=[address]:port instead")
                port = int(explicit_port)
            elif not port:
                port = 80

            if do_test:
                try:
                    logger.info("Testing connection to resolved address %s and port %s", parsed_ip, port)
                    self.__test(family, (parsed_ip, port))
                except RuntimeError:
                    logger.info("Failed TCP connection test using [%s]:%s", parsed_ip, port)
                    logger.debug("Failed TCP connection test using [%s]:%s", parsed_ip, port, exc_info=True)
                    continue
            return is_v6, parsed_ip, int(port), address_str

        msg = "All connection attempts failed for %s, use {phantom.connection_test: false} to disable it"
        raise RuntimeError(msg % address_str)

    def __test(self, af, sa):
        test_sock = self.socket_class(af)
        try:
            test_sock.settimeout(5)
            test_sock.connect(sa)
        except Exception:
            logger.debug("Exception on connect attempt [%s]:%s : %s", sa[0], sa[1], traceback.format_exc())
            msg = "TCP Connection test failed for [%s]:%s, use phantom.connection_test=0 to disable it"
            raise RuntimeError(msg % (sa[0], sa[1]))
        finally:
            test_sock.close()


def recursive_dict_update(d1, d2):
    # the actual field may be of union type, as in telegraf and pandora plugins: [dict, string]
    if not isinstance(d1, collections.abc.MutableMapping):
        return d2 if d2 is not None else d1
    for k, v in d2.items():
        if isinstance(v, collections.abc.Mapping):
            r = recursive_dict_update(d1.get(k, {}), v)
            d1[k] = r
        else:
            d1[k] = d2[k]
    return d1


class FileScanner(object):
    """
    Basic class for stats reader for continiuos reading file line by line

    Default line separator is a newline symbol. You can specify other separator
    via constructor argument
    """

    _BUFSIZE = 4096

    def __init__(self, path, sep="\n"):
        self.__path = path
        self.__sep = sep
        self.__closed = False
        self.__buffer = ""

    def _read_lines(self, chunk):
        self.__buffer += chunk
        portions = self.__buffer.split(self.__sep)
        for portion in portions[:-1]:
            yield portion
        self.__buffer = portions[-1]

    def _read_data(self, lines):
        raise NotImplementedError()

    def __iter__(self):
        with open(self.__path) as stats_file:
            while not self.__closed:
                chunk = stats_file.read(self._BUFSIZE)
                yield self._read_data(self._read_lines(chunk))

    def close(self):
        self.__closed = True


def tail_lines(filepath, lines_num, bufsize=8192):
    """Последние lines_num строк файла: str с переводами строк, в порядке файла."""
    chunks, newlines = [], 0
    with open(filepath, 'rb') as f:
        pos = f.seek(0, os.SEEK_END)
        # Лишний перевод строки нужен, чтобы отбросить обрывок первой прочитанной строки
        while pos > 0 and newlines <= lines_num:
            step = min(bufsize, pos)
            pos -= step
            f.seek(pos)
            chunks.append(f.read(step))
            newlines += chunks[-1].count(b'\n')
    tail = b''.join(reversed(chunks))
    if pos > 0:
        tail = tail[tail.index(b'\n') + 1 :]
    # Декодируем как open() в текстовом режиме: та же кодировка и универсальные переводы строк
    return io.TextIOWrapper(io.BytesIO(tail)).readlines()[-lines_num:]


class FileLockedError(RuntimeError):
    pass

    @classmethod
    def retry(cls, exception):
        return isinstance(exception, cls)


class FileMultiReader(object):
    def __init__(self, filename, provider_stop_event, cache_size=1024 * 1024 * 50):
        self.buffer = ""
        self.filename = filename
        self.cache_size = cache_size
        self._cursor_map = {}
        self._is_locked = False
        self._opened_file = open(self.filename)
        self.stop = provider_stop_event

    def close(self, force=False):
        self.wait_lock()
        self._opened_file.close()
        self.unlock()

    def get_file(self, cache_size=None):
        cache_size = self.cache_size if not cache_size else cache_size
        fileobj = FileLike(self, cache_size)
        return fileobj

    def read_with_lock(self, pos, _len=None):
        """
        Reads {_len} characters if _len is not None else reads line
        :param pos: start reading position
        :param _len: number of characters to read
        :rtype: (string, int)
        """
        # Конец проверяем до чтения: после пустого чтения генератор мог дописать хвост и завершиться.
        stopped = self.stop.is_set()
        self.wait_lock()
        try:
            self._opened_file.seek(pos)
            result = self._opened_file.read(_len) if _len is not None else self._opened_file.readline()
            stop_pos = self._opened_file.tell()
        finally:
            self.unlock()
        if not result and stopped:
            result = None
        return result, stop_pos

    @retry(
        wait_random_min=5,
        wait_random_max=20,
        stop_max_delay=10000,
        retry_on_exception=FileLockedError.retry,
        wrap_exception=True,
    )
    def wait_lock(self):
        if self._is_locked:
            raise FileLockedError('Generator output file {} is locked'.format(self.filename))
        else:
            self._is_locked = True
            return True

    def unlock(self):
        self._is_locked = False


class FileLike(object):
    def __init__(self, multireader, cache_size):
        """
        :type multireader: FileMultiReader
        """
        self.multireader = multireader
        self.cache_size = cache_size
        self._cursor = 0

    def read(self, _len=None):
        _len = self.cache_size if not _len else _len
        result, self._cursor = self.multireader.read_with_lock(self._cursor, _len)
        return result

    def readline(self):
        result, self._cursor = self.multireader.read_with_lock(self._cursor)
        return result


def get_callstack():
    """
    Get call stack, clean wrapper functions from it and present
    in dotted notation form
    """
    stack = inspect.stack(context=0)
    cleaned = [frame[3] for frame in stack if frame[3] != 'wrapper']
    return '.'.join(cleaned[1:])


def observetime(name=None, log=None):
    log = log or logger
    name_ = name

    def observetime_fixed(func):
        name = name_ or func.__name__

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            start_time = time.time()
            result = func(*args, **kwargs)
            duration = time.time() - start_time
            log.debug('%s completed in %s seconds', name, duration)
            return result

        return wrapper

    return observetime_fixed


def timeit(min_duration_sec):
    def timeit_fixed(func):
        def wrapper(*args, **kwargs):
            start_time = time.time()
            result = func(*args, **kwargs)
            stack = get_callstack()
            duration = time.time() - start_time
            if duration > min_duration_sec:
                logger.warning('Slow call of %s (stack: %s), duration %s', func.__name__, stack, duration)
            return result

        return wrapper

    return timeit_fixed


def for_all_methods(decorator, exclude=None):
    if exclude is None:
        exclude = []
    """
        Decorator for all methods in a class,
        shamelessly stolen from https://stackoverflow.com/questions/6307761
    """

    def decorate(cls):
        for attr in cls.__dict__:  # there's propably a better way to do this
            if callable(getattr(cls, attr)) and attr not in exclude:
                setattr(cls, attr, decorator(getattr(cls, attr)))
        return cls

    return decorate


class Cleanup:
    def __init__(self, tankworker):
        """

        :type tankworker: TankWorker
        """
        self._actions = []
        self.tankworker = tankworker

    def add_action(self, name, fn):
        """

        :type fn: function
        :type name: str
        """
        assert callable(fn)
        self._actions.append((name, fn))

    def __enter__(self):
        return self.add_action

    def __exit__(self, exc_type, exc_val, exc_tb):
        msgs = []
        if exc_type:
            msg = 'Exception occurred:\n{}: {}\n{}'.format(exc_type, exc_val, '\n'.join(traceback.format_tb(exc_tb)))
            self.tankworker.retcode = 1
            msgs.append(msg)
            logger.error(msg)
        logger.info('Trying to clean up')
        for name, action in reversed(self._actions):
            try:
                action()
            except Exception:
                msg = 'Exception occurred during cleanup action {}'.format(name)
                msgs.append(msg)
                logger.exception(msg)
        self.tankworker.add_msgs(*msgs)
        self.tankworker.save_finish_status()
        self.tankworker.core._collect_artifacts()
        self.tankworker.status = Status.TEST_FINISHED
        self.tankworker.core.close()
        return False  # re-raise exception


class Finish:
    def __init__(self, tankworker):
        """
        :type tankworker: TankWorker
        """
        self.worker = tankworker

    def __enter__(self):
        pass

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.worker.status = Status.TEST_FINISHING
        retcode = self.worker.retcode
        if exc_type:
            msg = 'Test interrupted:\n{}: {}\n{}'.format(exc_type, exc_val, '\n'.join(traceback.format_tb(exc_tb)))
            logger.error(msg)
            self.worker.add_msgs(msg)
            retcode = 1
        logger.info('TankWorker RC: %s', retcode)
        retcode = self.worker.core.plugins_end_test(retcode)
        self.worker.retcode = retcode
        return True  # swallow exception & proceed to post-processing


class TankapiLogFilter(logging.Filter):
    def filter(self, record):
        return record.name != 'tankapi'


class Status:
    TEST_POST_PROCESS = b'POST_PROCESS'
    TEST_INITIATED = b'INITIATED'
    TEST_PREPARING = b'PREPARING'
    TEST_NOT_FOUND = b'NOT_FOUND'
    TEST_WAITING_FOR_A_COMMAND_TO_RUN = b'WAITING_FOR_A_COMMAND_TO_RUN'
    TEST_RUNNING = b'RUNNING'
    TEST_FINISHING = b'FINISHING'
    TEST_FINISHED = b'FINISHED'


def get_test_path():
    try:
        from yatest import common

        return common.source_path('load/projects/yandex-tank')
    except ImportError:
        return os.path.dirname(os.path.dirname(os.path.dirname(__file__)))


def get_ssh_key_filenames(ssh_key_path: str) -> list[str]:
    if not ssh_key_path:
        return []
    absolute_key_path = pathlib.Path(os.path.expanduser(ssh_key_path))
    try:
        key_filenames = [str(f) for f in absolute_key_path.iterdir() if f.is_file()]
    except Exception as err:
        logger.warning('Could not access keys with %s path : %s', absolute_key_path, err)
        return []
    return key_filenames
