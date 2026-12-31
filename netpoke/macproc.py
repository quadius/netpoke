"""Which program is behind a process or a connection (macOS).

Everything here comes from libproc, the library behind `lsof` and Activity Monitor, called through
ctypes. A program may read this about processes of its own user: no admin rights, no permission
question, no extension. The structures are those of Apple's <sys/proc_info.h>; they have the same
layout on Apple silicon and on Intel. The library is reached through _lib() only, so the rest is
tested on any OS.
"""
import ctypes
import os
import socket
import subprocess
import sys
import unicodedata

from . import wintcp

IS_MAC = sys.platform == "darwin"

PROC_UID_ONLY = 4                       # proc_listpids: processes with this effective user id
PROC_PIDLISTFDS, PROC_PIDTBSDINFO = 1, 3        # proc_pidinfo
PROC_PIDFDSOCKETINFO = 3                # proc_pidfdinfo
PROX_FDTYPE_SOCKET = 2
SOCKINFO_TCP = 2
INI_IPV4 = 1
PATH_MAX_SIZE = 4096                    # PROC_PIDPATHINFO_MAXSIZE: a larger buffer is refused
KERN_ARGMAX = 1 << 20
# TCP states of <sys/proc_info.h> -> the numbers wintcp uses (Windows' MIB_TCP_STATE).
STATES = {0: 1, 1: 2, 2: 3, 3: 4, 4: 5, 5: 8, 6: 6, 7: 9, 8: 10, 9: 7, 10: 11}

_u8, _u16, _i16 = ctypes.c_uint8, ctypes.c_uint16, ctypes.c_int16
_u32, _i32, _u64, _i64 = ctypes.c_uint32, ctypes.c_int32, ctypes.c_uint64, ctypes.c_int64


class proc_bsdinfo(ctypes.Structure):
    _fields_ = [("pbi_flags", _u32), ("pbi_status", _u32), ("pbi_xstatus", _u32), ("pbi_pid", _u32),
                ("pbi_ppid", _u32), ("pbi_uid", _u32), ("pbi_gid", _u32), ("pbi_ruid", _u32),
                ("pbi_rgid", _u32), ("pbi_svuid", _u32), ("pbi_svgid", _u32), ("rfu_1", _u32),
                ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32),
                ("pbi_nfiles", _u32), ("pbi_pgid", _u32), ("pbi_pjobc", _u32), ("e_tdev", _u32),
                ("e_tpgid", _u32), ("pbi_nice", _i32), ("pbi_start_tvsec", _u64), ("pbi_start_tvusec", _u64)]


class proc_fdinfo(ctypes.Structure):
    _fields_ = [("proc_fd", _i32), ("proc_fdtype", _u32)]


class proc_fileinfo(ctypes.Structure):
    _fields_ = [("fi_openflags", _u32), ("fi_status", _u32), ("fi_offset", _i64), ("fi_type", _i32),
                ("fi_guardflags", _u32)]


class vinfo_stat(ctypes.Structure):
    _fields_ = [("vst_dev", _u32), ("vst_mode", _u16), ("vst_nlink", _u16), ("vst_ino", _u64),
                ("vst_uid", _u32), ("vst_gid", _u32), ("vst_times", _i64 * 8), ("vst_size", _i64),
                ("vst_blocks", _i64), ("vst_blksize", _i32), ("vst_flags", _u32), ("vst_gen", _u32),
                ("vst_rdev", _u32), ("vst_qspare", _i64 * 2)]


class sockbuf_info(ctypes.Structure):
    _fields_ = [("sbi_cc", _u32), ("sbi_hiwat", _u32), ("sbi_mbcnt", _u32), ("sbi_mbmax", _u32),
                ("sbi_lowat", _u32), ("sbi_flags", _i16), ("sbi_timeo", _i16)]


class _in6_part(ctypes.Structure):
    _fields_ = [("in6_hlim", _u8), ("in6_cksum", _i32), ("in6_ifindex", _u16), ("in6_hops", _i16)]


class in_sockinfo(ctypes.Structure):
    # Addresses are 16 bytes; an IPv4 one (INI_IPV4 in insi_vflag) is in the last four.
    _fields_ = [("insi_fport", _i32), ("insi_lport", _i32), ("insi_gencnt", _u64), ("insi_flags", _u32),
                ("insi_flow", _u32), ("insi_vflag", _u8), ("insi_ip_ttl", _u8), ("rfu_1", _u32),
                ("insi_faddr", _u8 * 16), ("insi_laddr", _u8 * 16), ("in4_tos", _u8), ("insi_v6", _in6_part)]


class tcp_sockinfo(ctypes.Structure):
    _fields_ = [("tcpsi_ini", in_sockinfo), ("tcpsi_state", _i32), ("tcpsi_timer", _i32 * 4),
                ("tcpsi_mss", _i32), ("tcpsi_flags", _u32), ("rfu_1", _u32), ("tcpsi_tp", _u64)]


class _soi_proto(ctypes.Union):
    # 528 bytes: the largest member (un_sockinfo, for Unix sockets), which is not used here.
    _fields_ = [("pri_tcp", tcp_sockinfo), ("_size", _u64 * 66)]


class socket_info(ctypes.Structure):
    _fields_ = [("soi_stat", vinfo_stat), ("soi_so", _u64), ("soi_pcb", _u64), ("soi_type", _i32),
                ("soi_protocol", _i32), ("soi_family", _i32), ("soi_options", _i16), ("soi_linger", _i16),
                ("soi_state", _i16), ("soi_qlen", _i16), ("soi_incqlen", _i16), ("soi_qlimit", _i16),
                ("soi_timeo", _i16), ("soi_error", _u16), ("soi_oobmark", _u32), ("soi_rcv", sockbuf_info),
                ("soi_snd", sockbuf_info), ("soi_kind", _i32), ("rfu_1", _u32), ("soi_proto", _soi_proto)]


class socket_fdinfo(ctypes.Structure):
    _fields_ = [("pfi", proc_fileinfo), ("psi", socket_info)]


_LIB = None


def _lib():
    """libSystem, which every program has loaded, with the functions used here declared."""
    global _LIB
    if _LIB is None:
        lib = ctypes.CDLL(None)
        c_int, ptr = ctypes.c_int, ctypes.c_void_p
        for name, restype, *argtypes in (
                ("proc_listpids", c_int, _u32, _u32, ptr, c_int),
                ("proc_pidinfo", c_int, c_int, c_int, _u64, ptr, c_int),
                ("proc_pidfdinfo", c_int, c_int, c_int, c_int, ptr, c_int),
                ("proc_pidpath", c_int, c_int, ptr, _u32),
                ("sysctl", c_int, ptr, ctypes.c_uint, ptr, ptr, ptr, ctypes.c_size_t),
                # Apple's own, undocumented: whom a helper process works for. Used by browsers'
                # and firewalls' code too; without it a helper just stands for itself.
                ("responsibility_get_pid_responsible_for_pid", c_int, c_int)):
            try:
                fn = getattr(lib, name)
            except AttributeError:
                continue
            fn.restype, fn.argtypes = restype, argtypes
        _LIB = lib
    return _LIB


# ---------------------------------------------------------------- processes

def process_path(pid):
    """Full path of a process's program, or "". Not cached: process ids are reused."""
    try:
        lib = _lib()
        buf = ctypes.create_string_buffer(PATH_MAX_SIZE)
        if lib.proc_pidpath(pid, buf, len(buf)) > 0:
            return os.fsdecode(buf.value)
        return _started_as(lib, pid)
    except (AttributeError, OSError, ctypes.ArgumentError):
        return ""


def _started_as(lib, pid):
    """The path a process was started with. proc_pidpath has no answer once the program's file is
    gone, as after an app updated itself while running."""
    mib = (ctypes.c_int * 3)(1, 49, pid)                # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(KERN_ARGMAX)
    buf = ctypes.create_string_buffer(KERN_ARGMAX)      # a smaller one gets the end, not the start
    if lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0 or size.value <= 4:
        return ""
    path = os.fsdecode(ctypes.string_at(ctypes.addressof(buf) + 4))     # after the argument count
    return path if path.startswith("/") else ""


def process_created(pid):
    """When a process started (microseconds), or None if it is gone. With the PID it identifies
    a process for sure: process ids are reused, never the pair."""
    try:
        info = proc_bsdinfo()
        size = ctypes.sizeof(info)
        if _lib().proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, ctypes.byref(info), size) != size:
            return None
        return info.pbi_start_tvsec * 1_000_000 + info.pbi_start_tvusec
    except (AttributeError, OSError, ctypes.ArgumentError):
        return None


def _pids(lib):
    size = lib.proc_listpids(PROC_UID_ONLY, os.getuid(), None, 0)       # room for all, and some
    if size <= 0:
        return []
    buf = (ctypes.c_int * (size // 4 + 64))()
    got = lib.proc_listpids(PROC_UID_ONLY, os.getuid(), buf, ctypes.sizeof(buf))
    return [p for p in buf[:max(got, 0) // 4] if p > 0]


def processes():
    """[(pid, path)] of this user's processes."""
    try:
        pids = _pids(_lib())
    except (AttributeError, OSError):
        return []
    return [(p, path) for p in pids if (path := process_path(p))]


def responsible_pid(pid):
    """The process a helper works for (Safari, for its network process), or `pid` itself."""
    try:
        got = _lib().responsibility_get_pid_responsible_for_pid(pid)
        return got if got > 0 else pid
    except (AttributeError, OSError, ctypes.ArgumentError):
        return pid


# Steam keeps the app it really runs in "Steam.AppBundle/Steam": the same program as Steam.app.
_BUNDLES = (".app", ".appbundle")


def _outermost(path):
    parts = (path or "").split("/")
    for i, part in enumerate(parts):
        if part.lower().endswith(_BUNDLES) and not part.startswith("."):
            return parts, i
    return parts, None


def app_key(path):
    """The name a program goes by in the settings: 'google chrome.app' for anything inside that
    app (its helpers too), else the program's own file name."""
    parts, i = _outermost((path or "").rstrip("/"))
    name = unicodedata.normalize("NFC", parts[-1 if i is None else i]).lower()
    return name[:-len(".appbundle")] + ".app" if name.endswith(".appbundle") else name


def bundle_path(path):
    """The app (its outermost .app) a program belongs to, or None."""
    parts, i = _outermost(path)
    if i is None:
        return None
    if parts[i].lower().endswith(".appbundle"):
        i = min(i + 1, len(parts) - 1)
    return "/".join(parts[:i + 1])


def _served_path(pid, path):
    """The program a system helper works for. Web pages in Safari, Mail and many other apps are
    loaded by com.apple.WebKit.Networking, a service of macOS that launchd starts: neither its path
    nor its parent says for whom. Other programs stand for themselves: asked the same question,
    macOS would answer 'Terminal' for a command typed there, and 'Netpoke' for what Netpoke opened."""
    if ".xpc/" in path and not bundle_path(path):
        other = responsible_pid(pid)
        if other != pid:
            return process_path(other) or path
    return path


def program_name(pid):
    """app_key of the program a process stands for."""
    path = process_path(pid)
    return app_key(_served_path(pid, path)) if path else f"pid {pid}"


# ---------------------------------------------------------------- connections

def _tcp_sockets(lib, pid):
    """The TCP sockets of one process, as tcp_sockinfo. The same object each time: read it at once."""
    n = 512
    while True:
        fds = (proc_fdinfo * n)()
        got = lib.proc_pidinfo(pid, PROC_PIDLISTFDS, 0, fds, ctypes.sizeof(fds)) // ctypes.sizeof(proc_fdinfo)
        if got < n or n >= 1 << 18:
            break
        n *= 4                                          # full: there may be more
    info = socket_fdinfo()
    ref, size = ctypes.byref(info), ctypes.sizeof(info)
    for i in range(max(got, 0)):
        if fds[i].proc_fdtype != PROX_FDTYPE_SOCKET:
            continue
        if lib.proc_pidfdinfo(pid, fds[i].proc_fd, PROC_PIDFDSOCKETINFO, ref, size) == size \
                and info.psi.soi_kind == SOCKINFO_TCP:
            yield info.psi.soi_proto.pri_tcp


def _port(v):
    return socket.ntohs(v & 0xFFFF)


_recent = []            # processes that connected lately: looked at first, there are seldom many


def client_pid(client_port, listen_port):
    """The process at the other end of a loopback connection to our listener, or None."""
    want = (socket.htons(client_port), socket.htons(listen_port))
    own = os.getpid()
    try:
        lib = _lib()
        pids = _pids(lib)
        alive = set(pids)
        first = [p for p in list(_recent) if p in alive and p != own]
        rest = [p for p in pids if p not in first and p != own]
        for pid in first + rest + [own]:
            seen_own_end = False
            for t in _tcp_sockets(lib, pid):
                ini = t.tcpsi_ini
                ports = (ini.insi_lport & 0xFFFF, ini.insi_fport & 0xFFFF)
                if ports == want and bytes(ini.insi_faddr[12:]) == b"\x7f\0\0\1":
                    if pid not in _recent[:1]:
                        _recent[:] = [pid, *(p for p in _recent if p != pid)][:8]
                    return pid
                seen_own_end = seen_own_end or ports == want[::-1]
        if seen_own_end:
            return None             # the list is right; it is another user's or a system process
    except (AttributeError, OSError):
        pass
    return _lsof_client(client_port, listen_port)


def _run(cmd, timeout=5):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def _lsof_client(client_port, listen_port):
    """client_pid for a macOS where our own look at the sockets does not find even our own end."""
    pid = None
    for line in _run(["/usr/sbin/lsof", "-nP", "-w", f"-iTCP:{client_port}", "-Fpn"]).splitlines():
        if line[:1] == "p" and line[1:].isdigit():
            pid = int(line[1:])
        elif line[:1] == "n" and line.endswith(f":{client_port}->127.0.0.1:{listen_port}"):
            return pid
    return None


def excluded_client(client_port, listen_port, exclusions):
    """The excluded program (its display name) that opened a connection to us, or None."""
    pid = client_pid(client_port, listen_port)
    path = process_path(pid) if pid else ""
    if not path:
        return None
    return exclusions.app(app_key(path)) or exclusions.app(app_key(_served_path(pid, path)))


def tcp_rows():
    """{family: rows} of this user's TCP sockets, in the form of wintcp.read_table."""
    out = {wintcp.AF_INET: [], wintcp.AF_INET6: []}
    lib = _lib()
    for pid in _pids(lib):
        for t in _tcp_sockets(lib, pid):
            ini = t.tcpsi_ini
            la, ra = bytes(ini.insi_laddr), bytes(ini.insi_faddr)
            if ini.insi_vflag & INI_IPV4:
                fam, la, ra = wintcp.AF_INET, socket.inet_ntoa(la[12:]), socket.inet_ntoa(ra[12:])
            else:
                fam = wintcp.AF_INET6
                la, ra = (socket.inet_ntop(socket.AF_INET6, a) for a in (la, ra))
            out[fam].append((STATES.get(t.tcpsi_state, 1), la, _port(ini.insi_lport), ra,
                             _port(ini.insi_fport), pid))
    return out


def _reader():
    """tcp_rows, one family at a time: the walk over all processes is done once per round."""
    last = {}

    def read(family):
        if family == wintcp.AF_INET:
            last.clear()
            last.update(tcp_rows())
        return last.pop(family, [])
    return read


def ConnSnapshot(path, also=(), **kw):
    """wintcp.ConnSnapshot (same file, read by wintcp.summarize) fed from this Mac's sockets."""
    return wintcp.ConnSnapshot(path, reader=_reader(), namer=program_name, also=also, **kw)


# ---------------------------------------------------------------- this Mac

def gateway(run=None):
    """The default gateway's address, or "" (none, or a VPN without one)."""
    for line in (run or _run)(["/sbin/route", "-n", "get", "default"]).splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "gateway":
            return value.strip()
    return ""


def raise_file_limit(want=10240):
    """macOS lets an app opened from the Finder have 256 files and sockets at once: too few for a
    proxy that every program on the Mac connects through."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard != resource.RLIM_INFINITY:
            want = min(want, hard)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except (ImportError, OSError, ValueError):
        pass
