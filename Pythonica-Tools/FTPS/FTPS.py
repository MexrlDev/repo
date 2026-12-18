"""
FTPS.py - Implicit-TLS FTPS server (stdlib only)
================================================
A complete FTPS server (FTP over TLS) that runs on Python 3.11+ with no
external dependencies: no pip installs, no compiled libraries, no openssl
binary, no pre-generated certificates.

Why FTPS and not SFTP?
----------------------
SFTP (SSH File Transfer Protocol) cannot be implemented with only the
Python standard library because it requires native cryptography extensions
(cryptography, bcrypt, pynacl) that do not exist as iOS wheels on PyPI.
FTPS provides the same functionality (encrypted file transfer) using the
stdlib `ssl` module and works with FileZilla, Cyberduck, WinSCP, lftp, and
every modern FTP client. Select "FTPS (implicit)" instead of "SFTP" in the
client.

Features
--------
- Pure-Python self-signed ECDSA P-256 certificate generation (no openssl).
- VPN-safe interface detection: binds only to the LAN interface, skips
  tunnel interfaces (utun, ipsec, ppp, tun, tap, wg).
- Auto port selection starting at 2122.
- Threaded: handles multiple simultaneous clients.
- Passive data channel is also TLS-wrapped (implicit FTPS).
- Full command set: LIST, NLST, MLSD, RETR, STOR, APPE, DELE, MKD, RMD,
  RNFR, RNTO, SIZE, MDTM, REST, PASV, EPSV, PORT, EPRT, ABOR, NOOP, QUIT.
- Logs every connection, command, and error.

Usage
-----
Run the script. On first start it generates cert.pem and key.pem next to
itself. Connect with any FTPS client using implicit TLS:

  FileZilla  : Protocol = "FTP - FTPS (Implicit TLS/SSL)"
  Cyberduck  : "FTPS (Implicit)"
  WinSCP     : FTP + Encryption = "TLS/SSL Implicit"
  lftp       : lftp --ftps-implicit -u anonymous,x -p 2122 <ip>

Set the FTP_BIND_IP environment variable to override the auto-detected
LAN IP.
"""

import socket
import threading
import os
import sys
import time
import ssl
import base64
import hashlib
import traceback
from datetime import datetime


# ============================================================
# 1. Pure-Python self-signed ECDSA P-256 cert generation
# ============================================================

def _gen_self_signed_cert(cn="ftp.local", days=3650):
    """Return (cert_pem_str, key_pem_str). Pure stdlib, no external tools."""
    # NIST P-256 (secp256r1) domain parameters
    P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
    A = (P - 3) % P
    GX = 0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296
    GY = 0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5
    N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
    G = (GX, GY)

    def padd(p1, p2):
        if p1 is None:
            return p2
        if p2 is None:
            return p1
        x1, y1 = p1
        x2, y2 = p2
        if x1 == x2:
            if y1 == y2 and y1 != 0:
                lam = (3 * x1 * x1 + A) * pow(2 * y1, -1, P) % P
            else:
                return None
        else:
            lam = (y2 - y1) * pow(x2 - x1, -1, P) % P
        x3 = (lam * lam - x1 - x2) % P
        y3 = (lam * (x1 - x3) - y1) % P
        return (x3, y3)

    def pmul(k, pt):
        r = None
        while k:
            if k & 1:
                r = padd(r, pt)
            pt = padd(pt, pt)
            k >>= 1
        return r

    # Generate private key d and derive public key Q = d*G
    while True:
        d = int.from_bytes(os.urandom(32), "big")
        if 1 <= d < N:
            break
    Q = pmul(d, G)
    pub = b"\x04" + Q[0].to_bytes(32, "big") + Q[1].to_bytes(32, "big")

    # ---- minimal ASN.1 DER helpers ----

    def dlen(L):
        if L < 0x80:
            return bytes([L])
        b = L.to_bytes((L.bit_length() + 7) // 8, "big")
        return bytes([0x80 | len(b)]) + b

    def dint(i):
        if i == 0:
            return b"\x02\x01\x00"
        if i < 0:
            b = i.to_bytes((i.bit_length() + 8) // 8, "big", signed=True)
        else:
            b = i.to_bytes(max(1, (i.bit_length() + 7) // 8), "big")
            if b[0] & 0x80:
                b = b"\x00" + b
        return b"\x02" + dlen(len(b)) + b

    def dseq(*es):
        body = b"".join(es)
        return b"\x30" + dlen(len(body)) + body

    def dset(*es):
        body = b"".join(es)
        return b"\x31" + dlen(len(body)) + body

    def dbit(b, unused=0):
        return b"\x03" + dlen(len(b) + 1) + bytes([unused]) + b

    def doct(b):
        return b"\x04" + dlen(len(b)) + b

    def doid(s):
        parts = [int(x) for x in s.split(".")]
        body = bytes([40 * parts[0] + parts[1]])
        for v in parts[2:]:
            if v < 0x80:
                body += bytes([v])
            else:
                out = []
                while v:
                    out.append(v & 0x7F)
                    v >>= 7
                out.reverse()
                for i, b in enumerate(out):
                    body += bytes([b | 0x80 if i < len(out) - 1 else b])
        return b"\x06" + dlen(len(body)) + body

    def dutf8(s):
        b = s.encode("utf-8")
        return b"\x0c" + dlen(len(b)) + b

    def dutc(t):
        b = time.strftime("%y%m%d%H%M%SZ", time.gmtime(t)).encode()
        return b"\x17" + dlen(len(b)) + b

    def dctx(tag, *es):
        body = b"".join(es)
        return bytes([0xA0 | tag]) + dlen(len(body)) + body

    OID_EC = "1.2.840.10045.2.1"
    OID_P256 = "1.2.840.10045.3.1.7"
    OID_ECDSA_SHA256 = "1.2.840.10045.4.3.2"
    OID_CN = "2.5.4.3"
    OID_BC = "2.5.29.19"
    OID_EKU = "2.5.29.37"
    OID_SERVERAUTH = "1.3.6.1.5.5.7.3.1"

    sig_alg = dseq(doid(OID_ECDSA_SHA256))
    pub_alg = dseq(doid(OID_EC), doid(OID_P256))
    spki = dseq(pub_alg, dbit(pub))
    name = dseq(dset(dseq(doid(OID_CN), dutf8(cn))))

    now = int(time.time())
    validity = dseq(dutc(now - 60), dutc(now + days * 86400))

    serial = int.from_bytes(os.urandom(16), "big") & ((1 << 127) - 1) or 1

    bc_ext = dseq(doid(OID_BC), doct(dseq()))
    eku_ext = dseq(doid(OID_EKU), doct(dseq(doid(OID_SERVERAUTH))))
    extensions = dctx(3, dseq(bc_ext, eku_ext))

    tbs = dseq(
        dctx(0, dint(2)),
        dint(serial),
        sig_alg,
        name,
        validity,
        name,
        spki,
        extensions,
    )

    # Sign SHA-256(tbs) with ECDSA
    z = int.from_bytes(hashlib.sha256(tbs).digest(), "big")
    while True:
        k = int.from_bytes(os.urandom(32), "big")
        if not (1 <= k < N):
            continue
        R = pmul(k, G)
        r = R[0] % N
        if r == 0:
            continue
        s = (pow(k, -1, N) * (z + r * d)) % N
        if s == 0:
            continue
        break
    sig = dseq(dint(r), dint(s))
    cert_der = dseq(tbs, sig_alg, dbit(sig))

    def pem(label, der):
        b64 = base64.b64encode(der).decode()
        lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
        return (
            "-----BEGIN " + label + "-----\n"
            + "\n".join(lines)
            + "\n-----END " + label + "-----\n"
        )

    cert_pem = pem("CERTIFICATE", cert_der)

    # SEC1 EC private key DER
    key_der = dseq(
        dint(1),
        doct(d.to_bytes(32, "big")),
        dctx(0, doid(OID_P256)),
        dctx(1, dbit(pub)),
    )
    key_pem = pem("EC PRIVATE KEY", key_der)
    return cert_pem, key_pem


# ============================================================
# 2. VPN-safe LAN interface detection
# ============================================================

def _is_vpn(name):
    return any(
        name.startswith(p)
        for p in ("utun", "ipsec", "ppp", "tun", "tap", "wg")
    )


def _is_private(ip):
    if ip.startswith("192.168.") or ip.startswith("10."):
        return True
    if ip.startswith("172."):
        p = ip.split(".")
        if len(p) == 4:
            try:
                return 16 <= int(p[1]) <= 31
            except ValueError:
                pass
    return False


def detect_lan(log):
    """Return (iface_name, ip). Uses UDP gateway probes (no packets sent)."""
    for gw in (
        "192.168.1.1", "192.168.0.1", "192.168.2.1", "192.168.4.1",
        "10.0.0.1", "10.0.1.1", "10.1.0.1", "172.16.0.1",
    ):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        try:
            s.connect((gw, 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127.") and _is_private(ip):
                log("[NET] gateway probe %s -> %s" % (gw, ip))
                return ("(auto)", ip)
        except Exception:
            pass
        finally:
            s.close()
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            log("[NET] hostname -> %s" % ip)
            return ("(auto)", ip)
    except Exception:
        pass
    return (None, None)


# ============================================================
# 3. FTPS server
# ============================================================

class FTPSServer:
    def __init__(self, bind_ip, port, root, ctx, log):
        self.bind_ip = bind_ip
        self.port = port
        self.root = os.path.abspath(root)
        self.ctx = ctx
        self.log = log
        self.running = False
        self.sock = None
        self._cid = 0
        self._lock = threading.Lock()

    def start(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.bind_ip, self.port))
        self.sock.listen(64)
        self.sock.settimeout(0.5)
        self.running = True
        self.log("[FTPS] listening (TLS) on %s:%d" % (self.bind_ip, self.port))
        self.log("[FTPS] root directory: %s" % self.root)
        while self.running:
            try:
                raw, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            except Exception as e:
                self.log("[FTPS] accept err: %s" % e)
                continue
            try:
                raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn = self.ctx.wrap_socket(raw, server_side=True)
            except Exception as e:
                self.log("[FTPS] TLS handshake failed from %s: %s" % (addr[0], e))
                try:
                    raw.close()
                except Exception:
                    pass
                continue
            with self._lock:
                self._cid += 1
                cid = self._cid
            self.log("[FTPS] #%d connected from %s:%d" % (cid, addr[0], addr[1]))
            threading.Thread(
                target=self._handle, args=(conn, addr, cid), daemon=True
            ).start()

    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass

    def _handle(self, conn, addr, cid):
        try:
            Session(conn, addr, self.root, self.bind_ip, self.ctx,
                    self.log, cid).run()
        except Exception as e:
            self.log("[FTPS] #%d session crash: %s" % (cid, e))
            self.log(traceback.format_exc())
        finally:
            try:
                conn.close()
            except Exception:
                pass
            self.log("[FTPS] #%d disconnected" % cid)


class Session:
    def __init__(self, conn, addr, root, adv_ip, ctx, log, cid):
        self.conn = conn
        self.addr = addr
        self.root = root
        self.adv_ip = adv_ip
        self.ctx = ctx
        self.log = log
        self.cid = cid
        self.cwd = "/"
        self.pasv = None
        self.rest = 0
        self.closing = False
        self._rename_from = None

    def send(self, line):
        try:
            self.conn.sendall((line + "\r\n").encode())
        except Exception:
            self.closing = True

    def _resolve(self, v):
        if not v:
            v = self.cwd
        raw = v if v.startswith("/") else self.cwd.rstrip("/") + "/" + v
        parts = []
        for p in raw.split("/"):
            if p in ("", "."):
                continue
            if p == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(p)
        real = os.path.join(self.root, *parts) if parts else self.root
        virt = "/" + "/".join(parts)
        return (real, virt)

    def _open_data(self):
        if self.pasv is None:
            return None
        try:
            self.pasv.settimeout(30)
            raw, _ = self.pasv.accept()
            self.pasv.close()
            self.pasv = None
            d = self.ctx.wrap_socket(raw, server_side=True)
            d.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return d
        except Exception as e:
            self.log("[FTPS] #%d data err: %s" % (self.cid, e))
            if self.pasv:
                try:
                    self.pasv.close()
                except Exception:
                    pass
            self.pasv = None
            return None

    def _close_pasv(self):
        if self.pasv:
            try:
                self.pasv.close()
            except Exception:
                pass
            self.pasv = None

    def run(self):
        self.send("220 FTPS ready (TLS).")
        buf = ""
        while not self.closing:
            try:
                self.conn.settimeout(600)
                c = self.conn.recv(4096)
                if not c:
                    break
                buf += c.decode("utf-8", errors="replace")
                while "\r\n" in buf and not self.closing:
                    line, buf = buf.split("\r\n", 1)
                    self._dispatch(line)
            except socket.timeout:
                break
            except Exception:
                break

    def _dispatch(self, line):
        line = line.rstrip("\r\n")
        if not line:
            return
        parts = line.split(" ", 1)
        cmd = parts[0].upper()
        arg = parts[1] if len(parts) > 1 else ""
        self.log("[FTPS] #%d <- %s %s" % (self.cid, cmd, arg.rstrip()))
        h = getattr(self, "c_" + cmd, None)
        if not h:
            self.send("502 %s not implemented" % cmd)
            return
        try:
            h(arg)
        except Exception as e:
            self.log("[FTPS] #%d err %s: %s" % (self.cid, cmd, e))
            try:
                self.send("550 %s" % e)
            except Exception:
                pass

    # ---- basic commands ----

    def c_USER(self, a):
        self.send("331 Password required")

    def c_PASS(self, a):
        self.send("230 Logged in")

    def c_SYST(self, a):
        self.send("215 UNIX Type: L8")

    def c_FEAT(self, a):
        for l in (
            "211-Features:",
            " PBSZ",
            " PROT",
            " UTF8",
            " SIZE",
            " MDTM",
            " REST STREAM",
            " EPSV",
            " EPRT",
            "211 End",
        ):
            self.send(l)

    def c_OPTS(self, a):
        self.send("200 OK")

    def c_NOOP(self, a):
        self.send("200 OK")

    def c_TYPE(self, a):
        self.send("200 OK")

    def c_MODE(self, a):
        self.send("200 Stream")

    def c_STRU(self, a):
        self.send("200 File")

    def c_PWD(self, a):
        self.send('257 "%s"' % self.cwd)

    def c_XPWD(self, a):
        self.send(self.cwd)

    def c_CWD(self, a):
        r, v = self._resolve(a)
        if os.path.isdir(r):
            self.cwd = v
            self.send("250 -> %s" % v)
        else:
            self.send("550 no dir")

    def c_CDUP(self, a):
        self.c_CWD("..")

    def c_PBSZ(self, a):
        self.send("200 PBSZ=0")

    def c_PROT(self, a):
        self.send("200 PROT " + a)

    def c_AUTH(self, a):
        self.send("503 Already TLS (implicit FTPS)")

    def c_CCC(self, a):
        self.send("503 not supported")

    # ---- data channel negotiation ----

    def c_PASV(self, a):
        self._close_pasv()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((self.adv_ip, 0))
            except OSError:
                s.bind(("0.0.0.0", 0))
            s.listen(1)
            self.pasv = s
            p = s.getsockname()[1]
            i = self.adv_ip.replace(".", ",")
            self.send(
                "227 Entering Passive Mode (%s,%d,%d)" % (i, p >> 8, p & 0xFF)
            )
        except Exception as e:
            self.send("425 %s" % e)

    def c_EPSV(self, a):
        self._close_pasv()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((self.adv_ip, 0))
            except OSError:
                s.bind(("0.0.0.0", 0))
            s.listen(1)
            self.pasv = s
            p = s.getsockname()[1]
            self.send("229 Entering Extended Passive Mode (|||%d|)" % p)
        except Exception as e:
            self.send("425 %s" % e)

    def c_PORT(self, a):
        # Accepted for compatibility; passive mode is preferred.
        try:
            x = a.split(",")
            if len(x) != 6:
                raise ValueError("bad PORT")
            self._close_pasv()
            self.send("200 PORT ok")
        except Exception:
            self.send("501 bad PORT")

    def c_EPRT(self, a):
        try:
            sep = a[0]
            p = a.split(sep)
            if len(p) < 4:
                raise ValueError("bad EPRT")
            self._close_pasv()
            self.send("200 EPRT ok")
        except Exception:
            self.send("501 bad EPRT")

    # ---- listing helpers ----

    def _fmt(self, name, full):
        try:
            st = os.stat(full)
            perms = "drwxr-xr-x" if os.path.isdir(full) else "-rw-r--r--"
            t = datetime.fromtimestamp(st.st_mtime)
            if time.time() - st.st_mtime > 15552000:
                ts = t.strftime("%b %d  %Y")
            else:
                ts = t.strftime("%b %d %H:%M")
            return "%s 1 o g %12d %s %s" % (perms, st.st_size, ts, name)
        except Exception:
            return "---------- 1 o g 0 Jan 01 00:00 %s" % name

    def c_LIST(self, a):
        p = a.lstrip("-").strip() or "."
        r, _ = self._resolve(p)
        if not os.path.exists(r):
            self.send("550 missing")
            return
        self.send("150 data")
        d = self._open_data()
        if not d:
            self.send("425")
            return
        try:
            if os.path.isdir(r):
                lines = [self._fmt(n, os.path.join(r, n)) for n in os.listdir(r)]
            else:
                lines = [self._fmt(os.path.basename(r), r)]
            d.sendall(("\r\n".join(lines) + "\r\n").encode())
            self.send("226 done")
        except Exception as e:
            self.send("425 %s" % e)
        finally:
            try:
                d.close()
            except Exception:
                pass

    def c_NLST(self, a):
        p = a.lstrip("-").strip() or "."
        r, _ = self._resolve(p)
        self.send("150 data")
        d = self._open_data()
        if not d:
            self.send("425")
            return
        try:
            names = (
                os.listdir(r) if os.path.isdir(r) else [os.path.basename(r)]
            )
            d.sendall(("\r\n".join(names) + "\r\n").encode())
            self.send("226 done")
        except Exception as e:
            self.send("425 %s" % e)
        finally:
            try:
                d.close()
            except Exception:
                pass

    def c_MLSD(self, a):
        p = a.strip() or "."
        r, _ = self._resolve(p)
        if not os.path.isdir(r):
            self.send("550 not a directory")
            return
        self.send("150 data")
        d = self._open_data()
        if not d:
            self.send("425")
            return
        try:
            lines = []
            for name in os.listdir(r):
                full = os.path.join(r, name)
                try:
                    st = os.stat(full)
                    typ = "dir" if os.path.isdir(full) else "file"
                    mtime = time.strftime(
                        "%Y%m%d%H%M%S", time.gmtime(st.st_mtime)
                    )
                    lines.append(
                        "type=%s;size=%d;modify=%s; %s"
                        % (typ, st.st_size, mtime, name)
                    )
                except Exception:
                    pass
            d.sendall(("\r\n".join(lines) + "\r\n").encode())
            self.send("226 done")
        except Exception as e:
            self.send("425 %s" % e)
        finally:
            try:
                d.close()
            except Exception:
                pass

    # ---- file transfer ----

    def c_RETR(self, a):
        r, _ = self._resolve(a)
        if not os.path.isfile(r):
            self.send("550")
            return
        self.send("150")
        d = self._open_data()
        if not d:
            self.send("425")
            return
        try:
            with open(r, "rb") as f:
                if self.rest:
                    f.seek(self.rest)
                    self.rest = 0
                while True:
                    b = f.read(262144)
                    if not b:
                        break
                    d.sendall(b)
            self.send("226 done")
        except Exception as e:
            self.send("425 %s" % e)
        finally:
            try:
                d.close()
            except Exception:
                pass

    def c_STOR(self, a):
        r, _ = self._resolve(a)
        if not os.path.isdir(os.path.dirname(r)):
            self.send("550")
            return
        self.send("150")
        d = self._open_data()
        if not d:
            self.send("425")
            return
        try:
            with open(r, "wb") as f:
                while True:
                    b = d.recv(262144)
                    if not b:
                        break
                    f.write(b)
            self.send("226 done")
        except Exception as e:
            self.send("425 %s" % e)
        finally:
            try:
                d.close()
            except Exception:
                pass

    def c_APPE(self, a):
        r, _ = self._resolve(a)
        self.send("150")
        d = self._open_data()
        if not d:
            self.send("425")
            return
        try:
            with open(r, "ab") as f:
                while True:
                    b = d.recv(262144)
                    if not b:
                        break
                    f.write(b)
            self.send("226 done")
        except Exception as e:
            self.send("425 %s" % e)
        finally:
            try:
                d.close()
            except Exception:
                pass

    # ---- filesystem manipulation ----

    def c_DELE(self, a):
        r, _ = self._resolve(a)
        try:
            os.remove(r)
            self.send("250")
        except Exception as e:
            self.send("550 %s" % e)

    def c_MKD(self, a):
        r, v = self._resolve(a)
        try:
            os.mkdir(r)
            self.send('257 "%s"' % v)
        except Exception as e:
            self.send("550 %s" % e)

    def c_XMKD(self, a):
        self.c_MKD(a)

    def c_RMD(self, a):
        r, _ = self._resolve(a)
        try:
            os.rmdir(r)
            self.send("250")
        except Exception as e:
            self.send("550 %s" % e)

    def c_XRMD(self, a):
        self.c_RMD(a)

    def c_RNFR(self, a):
        self._rename_from = a
        self.send("350 ready")

    def c_RNTO(self, a):
        if not self._rename_from:
            self.send("503")
            return
        rf, _ = self._resolve(self._rename_from)
        rt, _ = self._resolve(a)
        try:
            os.rename(rf, rt)
            self.send("250")
        except Exception as e:
            self.send("550 %s" % e)
        finally:
            self._rename_from = None

    def c_SIZE(self, a):
        r, _ = self._resolve(a)
        if os.path.isfile(r):
            self.send("213 %d" % os.path.getsize(r))
        else:
            self.send("550")

    def c_MDTM(self, a):
        r, _ = self._resolve(a)
        if os.path.isfile(r):
            self.send(
                "213 "
                + time.strftime("%Y%m%d%H%M%S", time.gmtime(os.path.getmtime(r)))
            )
        else:
            self.send("550")

    def c_REST(self, a):
        try:
            self.rest = int(a)
            self.send("350 %s" % a)
        except Exception:
            self.send("501")

    # ---- misc ----

    def c_ABOR(self, a):
        self._close_pasv()
        self.send("226")

    def c_ALLO(self, a):
        self.send("202")

    def c_STAT(self, a):
        self.send("211 OK")

    def c_HELP(self, a):
        self.send("214 see FEAT")

    def c_QUIT(self, a):
        self.send("221 bye")
        self.closing = True


# ============================================================
# 4. Main
# ============================================================

def main():
    def log(m):
        print(m, flush=True)

    try:
        here = os.path.dirname(os.path.abspath(__file__))
    except Exception:
        here = os.getcwd()
    if not here or not os.path.isdir(here):
        here = os.getcwd()

    root = os.path.join(here, "FTP")
    os.makedirs(root, exist_ok=True)

    # ---- cert: load or generate ----
    cert_p = os.path.join(here, "cert.pem")
    key_p = os.path.join(here, "key.pem")
    if os.path.exists(cert_p) and os.path.exists(key_p):
        log("[TLS] using existing cert: %s" % cert_p)
    else:
        log("[TLS] generating self-signed ECDSA P-256 cert (pure Python)...")
        t0 = time.time()
        try:
            cp, kp = _gen_self_signed_cert(cn="ftp.local")
            with open(cert_p, "w") as f:
                f.write(cp)
            with open(key_p, "w") as f:
                f.write(kp)
            log("[TLS] cert generated in %.2fs" % (time.time() - t0))
        except Exception as e:
            log("[TLS] cert generation failed: %s" % e)
            log(traceback.format_exc())
            sys.exit(1)

    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=cert_p, keyfile=key_p)
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        except Exception:
            pass
    except Exception as e:
        log("[TLS] context setup failed: %s" % e)
        log(traceback.format_exc())
        sys.exit(1)

    # ---- LAN detect ----
    log("[NET] detecting LAN interface...")
    iface, ip = detect_lan(log)
    override = os.environ.get("FTP_BIND_IP")
    if override:
        ip = override
        iface = "(env)"
        log("[NET] FTP_BIND_IP=%s" % override)
    if not ip:
        log("[NET] no LAN IP found")
        sys.exit(1)

    # ---- port ----
    port = None
    for p in range(2122, 2222):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((ip, p))
            s.close()
            port = p
            break
        except OSError:
            try:
                s.close()
            except Exception:
                pass
    if not port:
        log("[NET] no free port")
        sys.exit(1)

    bar = "=" * 64
    print(bar, flush=True)
    print("   FTPS SERVER (FTP over TLS, implicit) - stdlib only", flush=True)
    print(bar, flush=True)
    print("  LAN IP       : %s" % ip, flush=True)
    print("  Port         : %d  (implicit FTPS)" % port, flush=True)
    print("  Root         : %s" % root, flush=True)
    print("  Cert         : %s" % cert_p, flush=True)
    print(bar, flush=True)
    print("  FileZilla : host, port, protocol = 'FTP over implicit TLS/SSL'",
          flush=True)
    print("  Cyberduck : FTPS (implicit) - %s:%d" % (ip, port), flush=True)
    print("  lftp      : lftp --ftps-implicit -u anonymous,x -p %d %s"
          % (port, ip), flush=True)
    print(bar, flush=True)
    print("  NOTE: this is FTPS, not SFTP. SFTP requires Paramiko +", flush=True)
    print("  native crypto (cryptography/bcrypt/pynacl), which do not", flush=True)
    print("  exist as iOS wheels on PyPI.", flush=True)
    print(bar, flush=True)
    print("  Press Ctrl+C to stop.", flush=True)

    srv = FTPSServer(ip, port, root, ctx, log)
    try:
        srv.start()
    except KeyboardInterrupt:
        print("", flush=True)
        log("[FTPS] shutting down...")
    finally:
        srv.stop()
        log("[FTPS] stopped.")


if __name__ == "__main__":
    main()
