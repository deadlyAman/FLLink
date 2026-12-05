
import sys, socket, threading, time
sys.path.insert(0, r"D:\ai\Projects\Apps\FLLink\hub")
import tunnel
srv=socket.socket(); srv.bind(("127.0.0.1",0)); srv.listen(4); lp=srv.getsockname()[1]
def echo():
    while True:
        c,_=srv.accept()
        def h(c):
            try:
                while True:
                    d=c.recv(65536)
                    if not d: break
                    c.sendall(d)
            except OSError: pass
        threading.Thread(target=h,args=(c,),daemon=True).start()
threading.Thread(target=echo,daemon=True).start()
urls=[]; ev=threading.Event()
def on_url(u):
    print(time.strftime("%H:%M:%S"),"URL", u, flush=True)
    if u: urls.append(u); ev.set()
code=tunnel.new_code(); print("code", code)
h=tunnel.HostTunnel(lp, lambda m: print(time.strftime("%H:%M:%S"), m, flush=True), on_url, code); h.bridge_port=47779; h.start()
g=tunnel.GuestProxy(code, lambda m: print(time.strftime("%H:%M:%S"), "guest:", m, flush=True))
def connect():
    for i in range(40):
        try:
            c=socket.create_connection(("127.0.0.1",g.port),timeout=30); c.sendall(b"hi")
            if c.recv(10)==b"hi": return c
        except OSError: pass
        time.sleep(5)
    raise SystemExit("FAIL connect")
ok=False
try:
    ev.wait(180)
    c=connect(); print("connected")
    t0=time.time(); n=0
    while time.time()-t0<600:            # 10 min, a message every 30 s (like live edits)
        time.sleep(30); c.sendall(b"x%d"%n); assert c.recv(20)==b"x%d"%n; n+=1
    print("10 min soak ok, %d round trips"%n, flush=True)
    st=tunnel._load_state(); print("killing tunnel pid", st.get("pid"), flush=True)
    tunnel._kill(st["pid"])
    t1=time.time()
    try:
        c.sendall(b"y"); c.recv(10)
    except OSError: pass
    while len(urls)<2 and time.time()-t1<180: time.sleep(1)
    c=connect()
    print("guest reconnected via code after %.0fs; new url %s"%(time.time()-t1, urls[-1]), flush=True)
    c.sendall(b"after-failover"); print(c.recv(50))
    ok = len(urls)>=2 and urls[-1]!=urls[0]
finally:
    h.stop(); tunnel.stop_saved_tunnel()
    print("RESULT:", "PASS" if ok else "FAIL")
