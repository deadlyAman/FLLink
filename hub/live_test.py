
import sys, socket, threading, time
sys.path.insert(0, r"D:\ai\Projects\Apps\FLLink\hub")
import tunnel
srv=socket.socket(); srv.bind(("127.0.0.1",0)); srv.listen(4); lp=srv.getsockname()[1]
def echo():
    while True:
        c,_=srv.accept()
        def h(c):
            while True:
                d=c.recv(65536)
                if not d: break
                c.sendall(d)
        threading.Thread(target=h,args=(c,),daemon=True).start()
threading.Thread(target=echo,daemon=True).start()
got={}; ev=threading.Event()
def on_url(u):
    print("URL", u, flush=True)
    if u: got["u"]=u; ev.set()
code=tunnel.new_code(); print("code", code)
h=tunnel.HostTunnel(lp, lambda m: print(m, flush=True), on_url, code); h.bridge_port=47779; h.start()
ok=False
try:
    if not ev.wait(180): raise SystemExit("FAIL: no invite link")
    g=tunnel.GuestProxy(code, lambda m: print("guest:", m, flush=True))
    for attempt in range(12):
        try:
            c=socket.create_connection(("127.0.0.1",g.port),timeout=30)
            t=time.time(); c.sendall(b"ping"); d=c.recv(100)
            if not d: raise OSError("closed")
            print("echo", d, "round trip %.2fs"%(time.time()-t), flush=True)
            big=bytes(range(256))*4096*4
            t=time.time(); threading.Thread(target=lambda: c.sendall(big),daemon=True).start(); buf=bytearray()
            while len(buf)<len(big):
                x=c.recv(1<<20)
                if not x: break
                buf+=x
            print("4 MB through tunnel:", bytes(buf)==big, "%.1fs"%(time.time()-t), flush=True)
            print("idle 130 s (Cloudflare drops idle links at ~100 s)...", flush=True)
            time.sleep(130)
            c.sendall(b"after-idle"); print("after idle:", c.recv(100), flush=True)
            ok=True
            break
        except OSError as e:
            print("try", attempt, e, flush=True); time.sleep(5)
finally:
    h.stop(); tunnel.stop_saved_tunnel()
    print("RESULT:", "PASS" if ok else "FAIL")
