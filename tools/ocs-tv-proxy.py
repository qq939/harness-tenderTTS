import json
import socket
import threading
import time
import urllib.request

LISTEN_PORT = 18199
TV_PORT = 18099
TV_HINT = "192.168.8.203"
CIDR_PREFIX = "192.168.8."
_lock = threading.Lock()
_target = {"host": TV_HINT, "at": 0.0}


def pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def is_tv(host):
    try:
        with urllib.request.urlopen("http://%s:%d/ping" % (host, TV_PORT), timeout=0.25) as r:
            data = json.loads(r.read().decode("utf-8", "replace") or "{}")
            return data.get("app") == "ocs-tv"
    except Exception:
        return False


def find_tv():
    now = time.time()
    with _lock:
        if now - _target["at"] < 60 and is_tv(_target["host"]):
            return _target["host"]
    candidates = [TV_HINT] + [CIDR_PREFIX + str(i) for i in range(1, 255)]
    seen = set()
    for h in candidates:
        if h in seen:
            continue
        seen.add(h)
        if is_tv(h):
            with _lock:
                _target["host"] = h
                _target["at"] = time.time()
            print("TV", h, flush=True)
            return h
    return None


def handle(client):
    host = find_tv()
    if not host:
        client.close()
        return
    try:
        upstream = socket.create_connection((host, TV_PORT), timeout=3)
    except OSError:
        client.close()
        return
    threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
    pipe(upstream, client)
    try:
        client.close()
    except OSError:
        pass
    try:
        upstream.close()
    except OSError:
        pass


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", LISTEN_PORT))
    srv.listen(128)
    print("ocs-tv-proxy listening", LISTEN_PORT, flush=True)
    while True:
        client, _ = srv.accept()
        threading.Thread(target=handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
