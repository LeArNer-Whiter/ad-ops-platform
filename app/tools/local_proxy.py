r"""本地免认证转发代理

作用：监听 127.0.0.1:8899，把请求转发到上游 HTTP 代理，并自动注入
     Proxy-Authorization，这样浏览器端不需要再弹代理认证框。

用法（在 app 目录执行）：python tools\local_proxy.py
"""
import base64
import os
import socket
import threading

LISTEN_HOST = os.environ.get("LOCAL_PROXY_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LOCAL_PROXY_PORT", "8899"))

UPSTREAM_HOST = os.environ.get("UPSTREAM_PROXY_HOST", "198.51.100.10")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PROXY_PORT", "8080"))
UPSTREAM_USER = os.environ.get("UPSTREAM_PROXY_USER", "demo_proxy_user")
UPSTREAM_PASS = os.environ.get("UPSTREAM_PROXY_PASS", "CHANGE_ME")

PROXY_AUTH = "Basic " + base64.b64encode(
    f"{UPSTREAM_USER}:{UPSTREAM_PASS}".encode()
).decode()


def _pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except Exception:
        pass
    finally:
        for s in (dst, src):
            try:
                s.shutdown(socket.SHUT_WR)
            except Exception:
                pass


def _read_head(sock, limit=1024 * 512):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            return None, b""
        buf += chunk
        if len(buf) > limit:
            return None, b""
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head, rest


def handle(client):
    upstream = None
    try:
        client.settimeout(60)
        head, rest = _read_head(client)
        if head is None:
            return

        lines = head.split(b"\r\n")
        request_line = lines[0]
        method = request_line.split(b" ")[0].upper()

        upstream = socket.create_connection(
            (UPSTREAM_HOST, UPSTREAM_PORT), timeout=20
        )
        upstream.settimeout(60)

        headers = [
            ln
            for ln in lines[1:]
            if not ln.lower().startswith(b"proxy-authorization")
            and not ln.lower().startswith(b"proxy-connection")
        ]
        new_head = (
            request_line
            + b"\r\n"
            + b"\r\n".join(headers)
            + b"\r\nProxy-Authorization: "
            + PROXY_AUTH.encode()
            + b"\r\n\r\n"
        )
        upstream.sendall(new_head)
        if rest:
            upstream.sendall(rest)

        if method == b"CONNECT":
            resp_head, resp_rest = _read_head(upstream)
            if resp_head is None:
                return
            status = resp_head.split(b"\r\n")[0]
            if b" 200" not in status:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                return
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if resp_rest:
                client.sendall(resp_rest)

        t1 = threading.Thread(target=_pipe, args=(client, upstream), daemon=True)
        t2 = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except Exception:
        pass
    finally:
        for s in (client, upstream):
            try:
                if s:
                    s.close()
            except Exception:
                pass


def main():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((LISTEN_HOST, LISTEN_PORT))
    server.listen(200)
    print(f"listening on {LISTEN_HOST}:{LISTEN_PORT} -> "
          f"http://{UPSTREAM_HOST}:{UPSTREAM_PORT}", flush=True)
    while True:
        try:
            conn, _ = server.accept()
        except Exception:
            continue
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
