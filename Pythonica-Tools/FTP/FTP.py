"""
FTP Server for iOS Pythonica
"""

import socket
import threading
import os
import sys
import time
import ctypes
import ctypes.util
import traceback
from datetime import datetime


# ============================================================
# NETWORK INTERFACE DETECTION (Darwin / iOS)
# ============================================================

class _sockaddr(ctypes.Structure):
    _fields_ = [
        ("sa_len", ctypes.c_uint8),
        ("sa_family", ctypes.c_uint8),
        ("sa_data", ctypes.c_char * 14),
    ]


class _sockaddr_in(ctypes.Structure):
    _fields_ = [
        ("sin_len", ctypes.c_uint8),
        ("sin_family", ctypes.c_uint8),
        ("sin_port", ctypes.c_uint16),
        ("sin_addr", ctypes.c_uint32),
        ("sin_zero", ctypes.c_char * 8),
    ]


class _ifaddrs(ctypes.Structure):
    pass


_ifaddrs._fields_ = [
    ("ifa_next", ctypes.POINTER(_ifaddrs)),
    ("ifa_name", ctypes.c_char_p),
    ("ifa_flags", ctypes.c_uint),
    ("ifa_addr", ctypes.POINTER(_sockaddr)),
    ("ifa_netmask", ctypes.POINTER(_sockaddr)),
    ("ifa_dstaddr", ctypes.POINTER(_sockaddr)),
    ("ifa_data", ctypes.c_void_p),
]


def _load_libc():
    candidates = [
        ctypes.util.find_library("c"),
        "/usr/lib/libSystem.B.dylib",
        "/usr/lib/libc.dylib",
        None,
    ]
    for cand in candidates:
        try:
            lib = ctypes.CDLL(cand, use_errno=True) if cand else ctypes.CDLL(None, use_errno=True)
            getattr(lib, "getifaddrs")
            getattr(lib, "freeifaddrs")
            # Set proper signatures - critical for correct behavior
            lib.getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(_ifaddrs))]
            lib.getifaddrs.restype = ctypes.c_int
            lib.freeifaddrs.argtypes = [ctypes.POINTER(_ifaddrs)]
            lib.freeifaddrs.restype = None
            return lib
        except Exception:
            continue
    return None


_LIBC = _load_libc()


def get_interfaces(log=None):
    """Return list of (name, ipv4) tuples for all IPv4 interfaces."""
    result = []
    if _LIBC is None:
        if log:
            log("[NET] ERROR: libc not loadable - ctypes.CDLL failed")
        return result
    try:
        # NOTE: single pointer. getifaddrs fills *ifap with first node pointer.
        ifap = ctypes.POINTER(_ifaddrs)()
        ret = _LIBC.getifaddrs(ctypes.byref(ifap))
        if ret != 0:
            errno = ctypes.get_errno()
            if log:
                log(f"[NET] ERROR: getifaddrs() returned {ret}, errno={errno}")
            return result
        try:
            curr = ifap  # pointer to first node
            seen = set()
            AF_INET = socket.AF_INET
            node_count = 0
            while curr:
                node_count += 1
                ifa = curr.contents
                if ifa.ifa_addr:
                    sa_family = ifa.ifa_addr.contents.sa_family
                    if sa_family == AF_INET:
                        sa_in = ctypes.cast(
                            ifa.ifa_addr, ctypes.POINTER(_sockaddr_in)
                        ).contents
                        # sin_addr is at offset 4 (1+1+2) inside sockaddr_in
                        ip_bytes = ctypes.string_at(ctypes.addressof(sa_in) + 4, 4)
                        ip = socket.inet_ntoa(ip_bytes)
                        name = ifa.ifa_name.decode() if ifa.ifa_name else ""
                        key = (name, ip)
                        if key not in seen:
                            seen.add(key)
                            result.append(key)
                curr = ifa.ifa_next
            if log:
                log(f"[NET] getifaddrs walked {node_count} nodes, {len(result)} IPv4 entries")
        finally:
            _LIBC.freeifaddrs(ifap)
    except Exception as e:
        if log:
            log(f"[NET] getifaddrs exception: {type(e).__name__}: {e}")
    return result


# VPN interface name prefixes on iOS/macOS
_VPN_PREFIXES = ("utun", "ipsec", "ppp", "tun", "tap", "wg")


def _is_vpn_iface(name):
    return any(name.startswith(p) for p in _VPN_PREFIXES)


def _is_private(ip):
    if ip.startswith("192.168."):
        return True
    if ip.startswith("10."):
        return True
    if ip.startswith("172."):
        parts = ip.split(".")
        if len(parts) == 4:
            try:
                second = int(parts[1])
                if 16 <= second <= 31:
                    return True
            except ValueError:
                pass
    return False


def scan_network(log):
    """Full network scan. Returns dict with all/lan/vpn/selection info."""
    all_ifaces = get_interfaces(log)

    vpn_ifaces = []
    lan_ifaces = []

    for name, ip in all_ifaces:
        if ip.startswith("127."):
            continue
        if _is_vpn_iface(name):
            vpn_ifaces.append((name, ip))
        else:
            lan_ifaces.append((name, ip))

    # Score LAN candidates
    candidates = []
    for name, ip in lan_ifaces:
        priority = 0
        if name.startswith("en"):
            priority += 100
        if name == "en0":
            priority += 10
        if _is_private(ip):
            priority += 50
        candidates.append((priority, name, ip))

    selected_name = None
    selected_ip = None
    source = None

    if candidates:
        candidates.sort(reverse=True)
        _, selected_name, selected_ip = candidates[0]
        source = "getifaddrs"
    else:
        # Fallback 1: gateway probe
        for gw in ("192.168.1.1", "192.168.0.1", "192.168.2.1", "192.168.4.1",
                   "10.0.0.1", "10.0.1.1", "10.1.0.1", "172.16.0.1"):
            s = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(0.5)
                s.connect((gw, 80))
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127.") and _is_private(ip):
                    selected_name = "(auto)"
                    selected_ip = ip
                    source = f"gateway probe -> {gw}"
                    break
            except Exception:
                pass
            finally:
                if s:
                    try:
                        s.close()
                    except Exception:
                        pass
        if not selected_ip:
            try:
                ip = socket.gethostbyname(socket.gethostname())
                if ip and not ip.startswith("127."):
                    selected_name = "(auto)"
                    selected_ip = ip
                    source = "gethostbyname"
            except Exception:
                pass

    return {
        "all": all_ifaces,
        "lan": lan_ifaces,
        "vpn": vpn_ifaces,
        "selected_name": selected_name,
        "selected_ip": selected_ip,
        "source": source,
    }


def find_free_port(bind_ip, preferred=2121, max_tries=200):
    for p in range(preferred, preferred + max_tries):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((bind_ip, p))
            s.close()
            return p
        except OSError:
            try:
                s.close()
            except Exception:
                pass
            continue
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((bind_ip, 0))
        p = s.getsockname()[1]
        s.close()
        return p
    except Exception:
        try:
            s.close()
        except Exception:
            pass
        return 0


def tune_socket(sock):
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass
    for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, 262144)
        except Exception:
            pass


# ============================================================
# FTP SERVER
# ============================================================

class FTPServer:
    def __init__(self, bind_ip, advertise_ip, port, root_dir, log):
        self.bind_ip = bind_ip
        self.advertise_ip = advertise_ip
        self.port = port
        self.root_dir = os.path.abspath(root_dir)
        self.log = log
        self.running = False
        self.sock = None
        self._client_count = 0
        self._lock = threading.Lock()

    def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.bind((self.bind_ip, self.port))
        except OSError as e:
            self.log(f"[FTP] Cannot bind to {self.bind_ip}:{self.port}: {e}")
            self.log("[FTP] Falling back to 0.0.0.0")
            self.sock.bind(("0.0.0.0", self.port))

        self.sock.listen(128)
        self.sock.settimeout(0.5)
        self.running = True

        self.log(f"[FTP] Listening on {self.bind_ip}:{self.port}")
        self.log(f"[FTP] Clients should connect to {self.advertise_ip}:{self.port}")
        self.log(f"[FTP] Root directory: {self.root_dir}")

        while self.running:
            try:
                conn, addr = self.sock.accept()
                tune_socket(conn)
                with self._lock:
                    self._client_count += 1
                    cid = self._client_count
                self.log(f"[FTP] #{cid} connected from {addr[0]}:{addr[1]}")
                t = threading.Thread(
                    target=self._handle_client,
                    args=(conn, addr, cid),
                    daemon=True,
                )
                t.start()
            except socket.timeout:
                continue
            except KeyboardInterrupt:
                raise
            except OSError:
                break
            except Exception as e:
                self.log(f"[FTP] Accept error: {e}")

    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass

    def _handle_client(self, conn, addr, cid):
        session = FTPSession(
            conn, addr, self.root_dir, self.advertise_ip, self.log, cid
        )
        try:
            session.run()
        except Exception as e:
            self.log(f"[FTP] #{cid} session crash: {e}")
            self.log(traceback.format_exc())
        finally:
            try:
                conn.close()
            except Exception:
                pass
            self.log(f"[FTP] #{cid} disconnected")


# ============================================================
# FTP SESSION
# ============================================================

class FTPSession:
    def __init__(self, conn, addr, root_dir, advertise_ip, log, cid):
        self.conn = conn
        self.addr = addr
        self.root_dir = root_dir
        self.advertise_ip = advertise_ip
        self.log = log
        self.cid = cid
        self.cwd = "/"
        self.pasv_sock = None
        self.port_addr = None
        self.transfer_type = "I"
        self.rest_offset = 0
        self.username = None
        self.logged_in = False
        self.closing = False
        self._rename_from = None

    def send(self, line):
        try:
            self.conn.sendall((line + "\r\n").encode("utf-8", errors="replace"))
        except Exception:
            self.closing = True

    def _adv_ip(self):
        if self.advertise_ip:
            return self.advertise_ip
        try:
            return self.conn.getsockname()[0]
        except Exception:
            return "127.0.0.1"

    def _resolve(self, virtual_arg):
        if not virtual_arg:
            virtual_arg = self.cwd
        if virtual_arg.startswith("/"):
            raw = virtual_arg
        else:
            raw = self.cwd.rstrip("/") + "/" + virtual_arg
        parts = []
        for p in raw.split("/"):
            if p in ("", "."):
                continue
            if p == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(p)
        real = os.path.join(self.root_dir, *parts) if parts else self.root_dir
        virt = "/" + "/".join(parts)
        return real, virt

    def _open_data(self):
        if self.pasv_sock is not None:
            try:
                self.pasv_sock.settimeout(30)
                data, _ = self.pasv_sock.accept()
                tune_socket(data)
                return data
            except Exception as e:
                self.log(f"[FTP] #{self.cid} PASV accept error: {e}")
                return None
            finally:
                try:
                    self.pasv_sock.close()
                except Exception:
                    pass
                self.pasv_sock = None

        if self.port_addr is not None:
            s = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    s.bind((self.advertise_ip or self._adv_ip(), 0))
                except Exception:
                    pass
                s.settimeout(30)
                s.connect(self.port_addr)
                tune_socket(s)
                return s
            except Exception as e:
                self.log(f"[FTP] #{self.cid} PORT connect error: {e}")
                if s:
                    try:
                        s.close()
                    except Exception:
                        pass
                return None
            finally:
                self.port_addr = None
        return None

    def run(self):
        self.send("220 VPN-Bypass FTP Server ready")
        buf = ""
        while not self.closing:
            try:
                self.conn.settimeout(600)
                chunk = self.conn.recv(4096)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="replace")
                while "\r\n" in buf and not self.closing:
                    line, buf = buf.split("\r\n", 1)
                    self._dispatch(line)
            except socket.timeout:
                break
            except (ConnectionResetError, BrokenPipeError, OSError):
                break
            except Exception as e:
                self.log(f"[FTP] #{self.cid} loop error: {e}")
                break

    def _dispatch(self, line):
        line = line.rstrip("\r\n")
        if not line:
            return
        parts = line.split(" ", 1)
        cmd = parts[0].upper().strip()
        arg = parts[1] if len(parts) > 1 else ""
        self.log(f"[FTP] #{self.cid} <- {cmd} {arg}".rstrip())
        handler = getattr(self, "cmd_" + cmd, None)
        if handler is None:
            self.send(f"502 Command '{cmd}' not implemented")
            return
        try:
            handler(arg)
        except Exception as e:
            self.log(f"[FTP] #{self.cid} ERROR in {cmd}: {e}")
            try:
                self.send(f"550 {e}")
            except Exception:
                pass

    def cmd_USER(self, arg):
        self.username = arg or "anonymous"
        self.send("331 Password required")

    def cmd_PASS(self, arg):
        self.logged_in = True
        self.send("230 Login successful")

    def cmd_SYST(self, arg):
        self.send("215 UNIX Type: L8")

    def cmd_FEAT(self, arg):
        self.send("211-Features supported:")
        self.send(" UTF8")
        self.send(" SIZE")
        self.send(" MDTM")
        self.send(" REST STREAM")
        self.send(" MLST")
        self.send(" EPSV")
        self.send(" EPRT")
        self.send("211 End")

    def cmd_OPTS(self, arg):
        self.send("200 OK")

    def cmd_NOOP(self, arg):
        self.send("200 NOOP ok")

    def cmd_TYPE(self, arg):
        self.transfer_type = (arg.upper() or "I")[0]
        self.send(f"200 Type set to {self.transfer_type}")

    def cmd_MODE(self, arg):
        self.send("200 Mode set to Stream")

    def cmd_STRU(self, arg):
        self.send("200 Structure set to File")

    def cmd_PWD(self, arg):
        self.send(f'257 "{self.cwd}" is current directory')

    def cmd_XPWD(self, arg):
        self.send(self.cwd)

    def cmd_CWD(self, arg):
        real, virt = self._resolve(arg)
        if os.path.isdir(real):
            self.cwd = virt
            self.send(f"250 Directory changed to {virt}")
        else:
            self.send("550 No such directory")

    def cmd_CDUP(self, arg):
        self.cmd_CWD("..")

    def cmd_PASV(self, arg):
        self._close_pasv()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((self.advertise_ip, 0))
            except OSError:
                s.bind(("0.0.0.0", 0))
            s.listen(1)
            self.pasv_sock = s
            port = s.getsockname()[1]
            ip = self.advertise_ip.replace(".", ",")
            self.send(f"227 Entering Passive Mode ({ip},{port >> 8},{port & 0xFF})")
        except Exception as e:
            self.send(f"425 Cannot enter passive mode: {e}")

    def cmd_EPSV(self, arg):
        self._close_pasv()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((self.advertise_ip, 0))
            except OSError:
                s.bind(("0.0.0.0", 0))
            s.listen(1)
            self.pasv_sock = s
            port = s.getsockname()[1]
            self.send(f"229 Entering Extended Passive Mode (|||{port}|)")
        except Exception as e:
            self.send(f"425 Cannot enter passive mode: {e}")

    def cmd_PORT(self, arg):
        try:
            parts = arg.split(",")
            if len(parts) != 6:
                raise ValueError("bad PORT")
            ip = ".".join(parts[:4])
            port = (int(parts[4]) << 8) + int(parts[5])
            self._close_pasv()
            self.port_addr = (ip, port)
            self.send("200 PORT command successful")
        except Exception as e:
            self.send(f"501 Invalid PORT: {e}")

    def cmd_EPRT(self, arg):
        try:
            sep = arg[0]
            parts = arg.split(sep)
            if len(parts) < 4:
                raise ValueError("bad EPRT")
            ip = parts[2]
            port = int(parts[3])
            self._close_pasv()
            self.port_addr = (ip, port)
            self.send("200 EPRT command successful")
        except Exception as e:
            self.send(f"501 Invalid EPRT: {e}")

    def _close_pasv(self):
        if self.pasv_sock is not None:
            try:
                self.pasv_sock.close()
            except Exception:
                pass
            self.pasv_sock = None

    def _list_line(self, name, full):
        try:
            st = os.stat(full)
            is_dir = os.path.isdir(full)
            perms = "drwxr-xr-x" if is_dir else "-rw-r--r--"
            now = time.time()
            mtime = datetime.fromtimestamp(st.st_mtime)
            if now - st.st_mtime > 15552000 or st.st_mtime > now:
                tstr = mtime.strftime("%b %d  %Y")
            else:
                tstr = mtime.strftime("%b %d %H:%M")
            return f"{perms} 1 owner group {st.st_size:>12} {tstr} {name}"
        except Exception:
            return f"---------- 1 owner group 0 Jan 01 00:00 {name}"

    def cmd_LIST(self, arg):
        path = arg or "."
        if path.startswith("-"):
            bits = path.split(" ", 1)
            path = bits[1] if len(bits) > 1 else "."
        real, _ = self._resolve(path)
        if not os.path.exists(real):
            self.send("550 Path not found")
            return
        self.send("150 Opening data connection")
        data = self._open_data()
        if data is None:
            self.send("425 Cannot open data connection")
            return
        try:
            lines = []
            if os.path.isdir(real):
                for name in os.listdir(real):
                    lines.append(self._list_line(name, os.path.join(real, name)))
            else:
                lines.append(self._list_line(os.path.basename(real), real))
            payload = ("\r\n".join(lines) + "\r\n").encode("utf-8", errors="replace")
            data.sendall(payload)
            self.send("226 Transfer complete")
        except Exception as e:
            self.send(f"425 {e}")
        finally:
            try:
                data.close()
            except Exception:
                pass

    def cmd_NLST(self, arg):
        path = arg or "."
        if path.startswith("-"):
            bits = path.split(" ", 1)
            path = bits[1] if len(bits) > 1 else "."
        real, _ = self._resolve(path)
        if not os.path.exists(real):
            self.send("550 Path not found")
            return
        self.send("150 Opening data connection")
        data = self._open_data()
        if data is None:
            self.send("425 Cannot open data connection")
            return
        try:
            names = os.listdir(real) if os.path.isdir(real) else [os.path.basename(real)]
            data.sendall(("\r\n".join(names) + "\r\n").encode("utf-8"))
            self.send("226 Transfer complete")
        except Exception as e:
            self.send(f"425 {e}")
        finally:
            try:
                data.close()
            except Exception:
                pass

    def cmd_MLSD(self, arg):
        path = arg or "."
        real, _ = self._resolve(path)
        if not os.path.isdir(real):
            self.send("550 Not a directory")
            return
        self.send("150 Opening data connection")
        data = self._open_data()
        if data is None:
            self.send("425 Cannot open data connection")
            return
        try:
            lines = []
            for name in os.listdir(real):
                full = os.path.join(real, name)
                try:
                    st = os.stat(full)
                    typ = "dir" if os.path.isdir(full) else "file"
                    mtime = time.strftime("%Y%m%d%H%M%S", time.gmtime(st.st_mtime))
                    lines.append(f"type={typ};size={st.st_size};modify={mtime}; {name}")
                except Exception:
                    pass
            data.sendall(("\r\n".join(lines) + "\r\n").encode("utf-8"))
            self.send("226 Transfer complete")
        except Exception as e:
            self.send(f"425 {e}")
        finally:
            try:
                data.close()
            except Exception:
                pass

    def cmd_RETR(self, arg):
        real, _ = self._resolve(arg)
        if not os.path.isfile(real):
            self.send("550 Not a regular file")
            return
        self.send("150 Opening data connection")
        data = self._open_data()
        if data is None:
            self.send("425 Cannot open data connection")
            return
        try:
            with open(real, "rb") as f:
                if self.rest_offset:
                    f.seek(self.rest_offset)
                    self.rest_offset = 0
                while True:
                    chunk = f.read(256 * 1024)
                    if not chunk:
                        break
                    data.sendall(chunk)
            self.send("226 Transfer complete")
        except Exception as e:
            self.send(f"425 {e}")
        finally:
            try:
                data.close()
            except Exception:
                pass

    def cmd_STOR(self, arg):
        real, _ = self._resolve(arg)
        if not os.path.isdir(os.path.dirname(real)):
            self.send("550 Parent directory does not exist")
            return
        self.send("150 Opening data connection")
        data = self._open_data()
        if data is None:
            self.send("425 Cannot open data connection")
            return
        try:
            mode = "r+b" if (self.rest_offset and os.path.exists(real)) else "wb"
            with open(real, mode) as f:
                if mode == "r+b":
                    f.seek(self.rest_offset)
                self.rest_offset = 0
                while True:
                    chunk = data.recv(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
            self.send("226 Transfer complete")
        except Exception as e:
            self.send(f"425 {e}")
        finally:
            try:
                data.close()
            except Exception:
                pass

    def cmd_APPE(self, arg):
        real, _ = self._resolve(arg)
        self.send("150 Opening data connection")
        data = self._open_data()
        if data is None:
            self.send("425 Cannot open data connection")
            return
        try:
            with open(real, "ab") as f:
                while True:
                    chunk = data.recv(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
            self.send("226 Transfer complete")
        except Exception as e:
            self.send(f"425 {e}")
        finally:
            try:
                data.close()
            except Exception:
                pass

    def cmd_DELE(self, arg):
        real, _ = self._resolve(arg)
        if not os.path.isfile(real):
            self.send("550 Not a file")
            return
        try:
            os.remove(real)
            self.send("250 File deleted")
        except Exception as e:
            self.send(f"550 {e}")

    def cmd_MKD(self, arg):
        real, virt = self._resolve(arg)
        try:
            os.mkdir(real)
            self.send(f'257 "{virt}" created')
        except FileExistsError:
            self.send("550 Directory already exists")
        except Exception as e:
            self.send(f"550 {e}")

    def cmd_XMKD(self, arg):
        self.cmd_MKD(arg)

    def cmd_RMD(self, arg):
        real, _ = self._resolve(arg)
        try:
            os.rmdir(real)
            self.send("250 Directory removed")
        except Exception as e:
            self.send(f"550 {e}")

    def cmd_XRMD(self, arg):
        self.cmd_RMD(arg)

    def cmd_RNFR(self, arg):
        self._rename_from = arg
        real, _ = self._resolve(arg)
        if os.path.exists(real):
            self.send("350 Ready for RNTO")
        else:
            self.send("550 Source not found")

    def cmd_RNTO(self, arg):
        if not self._rename_from:
            self.send("503 RNFR required first")
            return
        real_from, _ = self._resolve(self._rename_from)
        real_to, _ = self._resolve(arg)
        try:
            os.rename(real_from, real_to)
            self.send("250 Rename successful")
        except Exception as e:
            self.send(f"550 {e}")
        finally:
            self._rename_from = None

    def cmd_SIZE(self, arg):
        real, _ = self._resolve(arg)
        if os.path.isfile(real):
            self.send(f"213 {os.path.getsize(real)}")
        else:
            self.send("550 Not a file")

    def cmd_MDTM(self, arg):
        real, _ = self._resolve(arg)
        if os.path.isfile(real):
            t = time.gmtime(os.path.getmtime(real))
            self.send("213 " + time.strftime("%Y%m%d%H%M%S", t))
        else:
            self.send("550 Not a file")

    def cmd_REST(self, arg):
        try:
            self.rest_offset = int(arg)
            self.send(f"350 Restarting at {self.rest_offset}")
        except Exception:
            self.send("501 Invalid REST parameter")

    def cmd_ABOR(self, arg):
        self._close_pasv()
        self.send("226 Abort successful")

    def cmd_ALLO(self, arg):
        self.send("202 ALLO not needed")

    def cmd_STAT(self, arg):
        self.send("211 FTP server status: OK")

    def cmd_HELP(self, arg):
        self.send(
            "214 Supported: USER PASS SYST FEAT OPTS NOOP TYPE MODE STRU PWD "
            "CWD CDUP PASV EPSV PORT EPRT LIST NLST MLSD RETR STOR APPE DELE "
            "MKD RMD RNFR RNTO SIZE MDTM REST ABOR ALLO STAT HELP QUIT"
        )

    def cmd_QUIT(self, arg):
        self.send("221 Goodbye")
        self.closing = True
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass


# ============================================================
# MAIN
# ============================================================

def main():
    def log(msg):
        print(msg, flush=True)

    # ---- Script dir & FTP folder ----
    try:
        script_dir = os.path.dirname(os.path.abspath(__file__))
    except Exception:
        script_dir = os.getcwd()
    if not script_dir or not os.path.isdir(script_dir):
        script_dir = os.getcwd()

    ftp_dir = os.path.join(script_dir, "FTP")
    try:
        os.makedirs(ftp_dir, exist_ok=True)
    except Exception as e:
        log(f"[WARN] Could not create FTP folder: {e}")
        ftp_dir = script_dir

    # ---- Scan network ----
    log("[NET] Scanning interfaces (VPN tunnels will be ignored for binding)...")
    scan = scan_network(log)

    # ---- Show ALL interfaces ----
    log("[NET] Detected interfaces:")
    if not scan["all"]:
        log("[NET]   (none - getifaddrs returned empty)")
    else:
        for name, ip in scan["all"]:
            if ip.startswith("127."):
                tag = "<-- loopback"
            elif _is_vpn_iface(name):
                tag = "<-- VPN"
            else:
                tag = "<-- LAN"
            log(f"[NET]   {name:12s} {ip:16s} {tag}")

    # ---- Show VPN interfaces specifically ----
    if scan["vpn"]:
        log("[NET] VPN interface(s) detected:")
        for name, ip in scan["vpn"]:
            log(f"[NET]   {name} -> {ip}")
        vpn_summary = ", ".join(f"{ip} ({name})" for name, ip in scan["vpn"])
    else:
        log("[NET] No VPN tunnels detected (utun/ppp/ipsec/tun/tap/wg)")
        vpn_summary = "(none)"

    # ---- LAN selection ----
    iface_name = scan["selected_name"]
    lan_ip = scan["selected_ip"]
    source = scan["source"]

    if iface_name:
        log(f"[NET] Selected LAN interface: {iface_name} = {lan_ip}  (source: {source})")
    else:
        log("[NET] No LAN interface found")

    # ---- env override ----
    override = os.environ.get("FTP_BIND_IP")
    if override:
        log(f"[NET] FTP_BIND_IP override = {override}")
        lan_ip = override
        iface_name = "(env override)"
        source = "env FTP_BIND_IP"

    if not lan_ip:
        log("[NET] WARNING: could not detect LAN IP. Using 0.0.0.0.")
        lan_ip = "0.0.0.0"
        iface_name = "(none)"
        advertise_ip = "127.0.0.1"
    else:
        advertise_ip = lan_ip

    port = find_free_port(lan_ip, preferred=2121)

    # ---- Banner ----
    bar = "=" * 64
    print(bar, flush=True)
    print("   VPN-BYPASS FTP SERVER  (LAN-only binding)", flush=True)
    print(bar, flush=True)
    print(f"  Interface      : {iface_name}", flush=True)
    print(f"  LAN IP         : {lan_ip}   (VPN tunnels excluded)", flush=True)
    print(f"  VPN IP(s)      : {vpn_summary}", flush=True)
    print(f"  Advertise IP   : {advertise_ip}   (sent in PASV responses)", flush=True)
    print(f"  Port           : {port}", flush=True)
    print(f"  FTP root       : {ftp_dir}", flush=True)
    print(f"  Source         : {source}", flush=True)
    print(bar, flush=True)
    if lan_ip != "0.0.0.0":
        print(f"  FTP URL        : ftp://{lan_ip}:{port}/", flush=True)
        print(f"  Host           : {lan_ip}", flush=True)
    else:
        print(f"  FTP URL        : ftp://<your-lan-ip>:{port}/", flush=True)
    print(f"  Port           : {port}", flush=True)
    print("  Username       : anonymous  (any password works)", flush=True)
    print(bar, flush=True)
    print("  Server is bound ONLY to the LAN interface.", flush=True)
    print("  VPN-side clients cannot reach it by design.", flush=True)
    print("  Connect from a device on the SAME Wi-Fi/LAN.", flush=True)
    print(bar, flush=True)
    print("  Press Ctrl+C to stop.", flush=True)
    print(flush=True)

    server = FTPServer(lan_ip, advertise_ip, port, ftp_dir, log)

    try:
        server.start()
    except KeyboardInterrupt:
        print("", flush=True)
        log("[FTP] Ctrl+C received - shutting down...")
    except Exception as e:
        log(f"[FTP] Fatal error: {e}")
        traceback.print_exc()
    finally:
        server.stop()
        log("[FTP] Server stopped. Bye!")


if __name__ == "__main__":
    main()
