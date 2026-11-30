# -*- coding: utf-8 -*-
# NetworkBrowser/smbscan.py - pure Python replacement for the C module "netscan"
#
# Same interface and same return formats as netscan:
#   netzInfo(subnet)                          -> [['host', name, ip, mac, workgroup, service], ...]
#   smbShare(ip, name, user, password)        -> [['smbShare', name, ip, share, type, comment], ...]
#   nfsShare(ip, name)                        -> [['nfsShare', name, ip, ip, export, ''], ...]
#
# - Host discovery: NetBIOS node status (NBSTAT, like nbtscan), stdlib only.
#   pysmb can not be used here: it drops MAC and workgroup and queries serially.
# - CIFS shares:    pysmb (SMBConnection.listShares)
# - NFS exports:    ONC-RPC (portmap + mountd EXPORT), stdlib only, no showmount needed

import ipaddress
import random
import selectors
import socket
import struct
import time

try:
	from smb.SMBConnection import SMBConnection
	from smb.base import SharedDevice
	PYSMB_AVAILABLE = True
except ImportError:
	PYSMB_AVAILABLE = False

NBNS_PORT = 137
NULL_MAC = "00:00:00:00:00:00"
MAX_HOSTS = 1024            # safety net against e.g. a typed /8
PROBE_TCP445 = True         # also list hosts without NetBIOS (SMB-only NAS, Win10/11 w/o NetBIOS)


# ---------------------------------------------------------------- NetBIOS (NBSTAT)

def _nbstat_request(trn_id):
	name = b"*" + b"\x00" * 15
	enc = b"".join(bytes((0x41 + (c >> 4), 0x41 + (c & 0x0F))) for c in name)
	return struct.pack(">HHHHHH", trn_id, 0, 1, 0, 0, 0) + b"\x20" + enc + b"\x00" + struct.pack(">HH", 0x21, 1)


def _skip_name(data, off):
	while True:
		ln = data[off]
		if ln == 0:
			return off + 1
		if ln & 0xC0 == 0xC0:
			return off + 2
		off += 1 + ln


def _parse_nbstat(data):
	"""Returns (name, workgroup, service, mac) or None."""
	try:
		flags, qd, an = struct.unpack(">HHH", data[2:8])
		if not flags & 0x8000 or flags & 0x000F or an < 1:
			return None
		off = 12
		for _ in range(qd):
			off = _skip_name(data, off) + 4
		off = _skip_name(data, off)
		rtype = struct.unpack(">H", data[off:off + 2])[0]
		if rtype != 0x21:
			return None
		off += 10                                   # type, class, ttl, rdlength
		count = data[off]
		off += 1
		names = []
		for _ in range(count):
			raw = data[off:off + 15].decode("ascii", "replace").rstrip(" \x00")
			suffix = data[off + 15]
			nflags = struct.unpack(">H", data[off + 16:off + 18])[0]
			names.append((raw, suffix, bool(nflags & 0x8000)))   # (name, suffix, is_group)
			off += 18
		mac = data[off:off + 6]
		mac = ":".join("%02x" % c for c in mac) if len(mac) == 6 else NULL_MAC
	except (IndexError, struct.error):
		return None
	if not names:
		return None
	host = next((n for n, s, g in names if s == 0x00 and not g), names[0][0])
	group = next((n for n, s, g in names if s == 0x00 and g), "")
	service = "File Server" if any(s == 0x20 and not g for n, s, g in names) else "Workstation"
	return host, group, service, mac


def _nbstat_scan(ips, rounds=2, wait=0.8):
	found = {}
	pending = list(ips)
	sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
	try:
		for _ in range(rounds):
			req = _nbstat_request(random.randint(1, 0xFFFF))
			for ip in pending:
				try:
					sock.sendto(req, (ip, NBNS_PORT))
				except OSError:
					pass
			deadline = time.time() + wait
			while True:
				left = deadline - time.time()
				if left <= 0:
					break
				sock.settimeout(left)
				try:
					data, addr = sock.recvfrom(4096)
				except socket.timeout:
					break
				except OSError:
					continue
				info = _parse_nbstat(data)
				if info and addr[0] not in found:
					found[addr[0]] = info
			pending = [ip for ip in pending if ip not in found]
			if not pending:
				break
	finally:
		sock.close()
	return found


def _probe_tcp(ips, port, timeout=0.6, chunk=64):
	"""Parallel non-blocking connect; returns the set of IPs with an open port."""
	alive = set()
	for i in range(0, len(ips), chunk):
		sel = selectors.DefaultSelector()
		socks = []
		try:
			for ip in ips[i:i + chunk]:
				s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
				s.setblocking(False)
				socks.append(s)
				try:
					s.connect_ex((ip, port))
					sel.register(s, selectors.EVENT_WRITE, ip)
				except (OSError, ValueError):
					pass
			deadline = time.time() + timeout
			while len(sel.get_map()):
				left = deadline - time.time()
				if left <= 0:
					break
				for key, _ in sel.select(left):
					if key.fileobj.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:
						alive.add(key.data)
					sel.unregister(key.fileobj)
		finally:
			sel.close()
			for s in socks:
				s.close()
	return alive


def _tcp_open(ip, port, timeout=2):
	try:
		socket.create_connection((ip, port), timeout).close()
		return True
	except OSError:
		return False


def netzInfo(subnet):
	"""Replacement for netscan.netzInfo()."""
	try:
		net = ipaddress.ip_network(subnet, strict=False)
	except ValueError:
		return []
	if net.version != 4 or net.num_addresses > MAX_HOSTS:
		return []
	ips = [str(h) for h in net.hosts()]

	found = _nbstat_scan(ips)
	results = []
	for ip, (name, group, service, mac) in found.items():
		results.append(["host", name, ip, mac, group, service])

	if PROBE_TCP445:
		rest = [ip for ip in ips if ip not in found]
		for ip in sorted(_probe_tcp(rest, 445)):
			# no NetBIOS answer: use IP as name, NULL_MAC makes the browser also try NFS
			results.append(["host", ip, ip, NULL_MAC, "", "SMB Server"])

	results.sort(key=lambda x: tuple(int(p) for p in x[2].split(".")))
	return results


# ---------------------------------------------------------------- CIFS (pysmb)

def _list_shares(hostip, hostname, username, password, port):
	conn = SMBConnection(username, password, "enigma2", hostname.strip(),
						 use_ntlm_v2=True, is_direct_tcp=(port == 445))
	try:
		if not conn.connect(hostip, port, timeout=5):
			return None
		return conn.listShares(timeout=5)
	finally:
		try:
			conn.close()
		except Exception:
			pass


def smbShare(hostip, hostname, username='guest', password='guest'):
	"""Replacement for netscan.smbShare(): lists CIFS disk shares via pysmb."""
	results = []
	if not PYSMB_AVAILABLE:
		print("[smbscan] python3-pysmb not installed")
		return results

	if _tcp_open(hostip, 445):
		port = 445
	elif _tcp_open(hostip, 139):
		port = 139
	else:
		return results

	creds = [(username, password)]
	if (username, password) == ('guest', 'guest'):
		creds.append(('', ''))                      # some servers want a real anonymous login

	shares = None
	for user, pwd in creds:
		try:
			shares = _list_shares(hostip, hostname, user, pwd, port)
		except Exception as e:
			print("[smbscan] smbShare %s (user '%s') failed: %s" % (hostip, user, e))
			shares = None
		if shares is not None:
			break

	for share in shares or []:
		if share.type != SharedDevice.DISK_TREE or share.isSpecial or share.name.endswith('$'):
			continue                                # skip IPC$, C$, ADMIN$, printers
		results.append(['smbShare', hostname, hostip, share.name, 'Disk', share.comments or ''])
	return results


# ---------------------------------------------------------------- NFS (ONC-RPC)

def _recvn(sock, n):
	buf = b""
	while len(buf) < n:
		chunk = sock.recv(n - len(buf))
		if not chunk:
			raise OSError("connection closed")
		buf += chunk
	return buf


def _rpc_call(sock, prog, vers, proc, args=b""):
	xid = random.getrandbits(32)
	msg = struct.pack(">IIIIII", xid, 0, 2, prog, vers, proc) + struct.pack(">IIII", 0, 0, 0, 0) + args
	sock.sendall(struct.pack(">I", 0x80000000 | len(msg)) + msg)
	data = b""
	while True:
		(hdr,) = struct.unpack(">I", _recvn(sock, 4))
		data += _recvn(sock, hdr & 0x7FFFFFFF)
		if hdr & 0x80000000:
			break
	rxid, mtype, rstat = struct.unpack(">III", data[:12])
	if rxid != xid or mtype != 1 or rstat != 0:
		raise OSError("rpc call denied")
	_, vlen = struct.unpack(">II", data[12:20])
	off = 20 + ((vlen + 3) & ~3)
	(astat,) = struct.unpack(">I", data[off:off + 4])
	if astat != 0:
		raise OSError("rpc accept_stat %d" % astat)
	return data[off + 4:]


def _xdr_u32(data, off):
	return struct.unpack(">I", data[off:off + 4])[0], off + 4


def _xdr_string(data, off):
	ln, off = _xdr_u32(data, off)
	return data[off:off + ln].decode("utf-8", "replace"), off + ((ln + 3) & ~3)


def _nfs_exports(hostip, timeout=5):
	PMAP, MOUNT = 100000, 100005
	with socket.create_connection((hostip, 111), timeout) as sock:
		sock.settimeout(timeout)
		port = 0
		for vers in (3, 1, 2):
			reply = _rpc_call(sock, PMAP, 2, 3, struct.pack(">IIII", MOUNT, vers, 6, 0))   # GETPORT, TCP
			(port,) = struct.unpack(">I", reply[:4])
			if port:
				break
	if not port:
		return []
	with socket.create_connection((hostip, port), timeout) as sock:
		sock.settimeout(timeout)
		body = _rpc_call(sock, MOUNT, vers, 5)                                              # EXPORT
	exports = []
	off = 0
	while True:
		more, off = _xdr_u32(body, off)
		if not more:
			break
		path, off = _xdr_string(body, off)
		while True:                                                                         # skip group list
			more_groups, off = _xdr_u32(body, off)
			if not more_groups:
				break
			_, off = _xdr_string(body, off)
		exports.append(path)
	return exports


def nfsShare(hostip, hostname):
	"""Replacement for netscan.nfsShare(): lists NFS exports (portmap + mountd)."""
	try:
		exports = _nfs_exports(hostip)
	except Exception:
		return []
	return [['nfsShare', hostname, hostip, hostip, path, ''] for path in exports]
