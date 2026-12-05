// fllink_core.dll - loaded into FL64.exe by the FLLink launcher.
// * Hops onto FL's UI thread (window-proc subclass + SetTimer, 20 ms): FL gives controller
//   scripts no timer, and FL API calls must run on the UI thread.
// * Runs the FLLink sync logic (device_FLLink.py) inside FL's own Python.
// * Owns the Hub socket (FL's Python sandbox blocks sockets/files): frames are length-prefixed
//   JSON, exactly what the old MIDI-script used, so FLLink Hub is unchanged.
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <stdio.h>
#include <string>
#include <vector>
#include <deque>
#include <mutex>

static HWND g_main;
static WNDPROC g_oldProc;
static const UINT WM_FLLINK_INIT = WM_APP + 0x4C1;
static const UINT_PTR TIMER_ID = 0x4C1C;
static char g_dir[MAX_PATH], g_logPath[MAX_PATH];

static void logf(const char* fmt, ...) {
    FILE* f = nullptr;
    if (fopen_s(&f, g_logPath, "a") != 0 || !f) return;
    SYSTEMTIME t; GetLocalTime(&t);
    fprintf(f, "%02d:%02d:%02d.%03d [%lu] ", t.wHour, t.wMinute, t.wSecond, t.wMilliseconds, GetCurrentProcessId());
    va_list ap; va_start(ap, fmt); vfprintf(f, fmt, ap); va_end(ap);
    fputc('\n', f); fclose(f);
}

// ---------------------------------------------------------------- Python C-API (runtime)
static struct {
    int (*IsInit)(void); int (*Ensure)(void); void (*Release)(int);
    int (*Run)(const char*); void* (*AddModule)(const char*); void* (*GetAttr)(void*, const char*);
    const char* (*AsUTF8)(void*); void (*DecRef)(void*); void (*ErrClear)(void);
    void* (*NewInterp)(void); void* (*Swap)(void*); void* (*Unchecked)(void);
    void (*Restore)(void*); void* (*Save)(void);
    void* (*InterpMain)(void); void* (*TsInterp)(void*);
    void* (*ModCreate2)(void*, int); void* (*ModDict)(void); int (*DictSet)(void*, const char*, void*);
    void* (*FromSpec2)(void*, void*, int); int (*ExecDef)(void*, void*);
    void* (*ErrGetRaised)(void); void* (*ObjStr)(void*);
} py;
static void* g_ts;          // our own sub-interpreter's thread state (shared GIL)

static bool loadPy() {
    HMODULE h = GetModuleHandleA("python312.dll");
    if (!h) return false;
#define R(n, s) *(FARPROC*)&py.n = GetProcAddress(h, s); if (!py.n) { logf("missing %s", s); return false; }
    R(IsInit, "Py_IsInitialized") R(Ensure, "PyGILState_Ensure") R(Release, "PyGILState_Release")
    R(Run, "PyRun_SimpleString") R(AddModule, "PyImport_AddModule") R(GetAttr, "PyObject_GetAttrString")
    R(AsUTF8, "PyUnicode_AsUTF8") R(DecRef, "Py_DecRef") R(ErrClear, "PyErr_Clear")
    R(NewInterp, "Py_NewInterpreter") R(Swap, "PyThreadState_Swap") R(Unchecked, "_PyThreadState_UncheckedGet")
    R(Restore, "PyEval_RestoreThread") R(Save, "PyEval_SaveThread")
    R(InterpMain, "PyInterpreterState_Main") R(TsInterp, "PyThreadState_GetInterpreter")
    R(FromSpec2, "PyModule_FromDefAndSpec2") R(ExecDef, "PyModule_ExecDef")
    R(ErrGetRaised, "PyErr_GetRaisedException") R(ObjStr, "PyObject_Str")
    R(ModCreate2, "PyModule_Create2") R(ModDict, "PyImport_GetModuleDict") R(DictSet, "PyDict_SetItemString")
#undef R
    return true;
}

static std::string runRaw(const std::string& src) {
    std::string out;
    void* ts = py.Unchecked();
    py.Run(src.c_str());
    void* after = py.Unchecked();
    if (after != ts) {
        static int n; if (n++ < 3) logf("FL switched python thread state during our call - restoring");
        py.Swap(ts);
    }
    void* m = py.AddModule("__main__");
    if (m) {
        void* o = py.GetAttr(m, "_fllink_out");
        if (o) { const char* s = py.AsUTF8(o); if (s) out = s; else py.ErrClear(); py.DecRef(o); }
        else py.ErrClear();
    }
    return out;
}

// Run src in OUR interpreter. FL keeps its own per-script interpreters; if one of them is
// attached on this thread right now (we're nested inside FL's Python) we skip this tick.
static bool g_skipped;
// FL runs several interpreters on its UI thread. We pin the one the bridge started in and only
// run when we can be in it: either it's attached right now, or PyGILState lands us in it.
static void* g_interp;
struct PyEnter {
    bool ok = false, ens = false; int g = 0;
    PyEnter() {
        void* cur = py.Unchecked();
        if (cur) { ok = !g_interp || py.TsInterp(cur) == g_interp; return; }
        g = py.Ensure(); ens = true;
        void* now = py.Unchecked();
        ok = now && (!g_interp || py.TsInterp(now) == g_interp);
    }
    ~PyEnter() { if (ens) py.Release(g); }
};
static std::string runPy(const std::string& src) {
    PyEnter e;
    if (!e.ok) { g_skipped = true; return "SKIP"; }
    return runRaw(src);
}

static bool makeInterp() {
    if (py.Unchecked()) { logf("python busy on UI thread, retry"); return false; }
    int g = py.Ensure();
    void* mainTs = py.Swap(nullptr); py.Swap(mainTs);
    g_ts = py.NewInterp();                    // legacy config: shared GIL, all extensions allowed
    if (!g_ts) { py.ErrClear(); logf("Py_NewInterpreter failed"); py.Swap(mainTs); py.Release(g); return false; }
    py.Swap(mainTs);
    py.Release(g);
    logf("own python interpreter created");
    return true;
}

static std::string readFile(const std::string& path) {
    std::string s; FILE* f = nullptr;
    if (fopen_s(&f, path.c_str(), "rb") != 0 || !f) return s;
    char buf[8192]; size_t n;
    while ((n = fread(buf, 1, sizeof buf, f)) > 0) s.append(buf, n);
    fclose(f); return s;
}

static std::string hexOf(const std::string& s) {
    static const char* d = "0123456789abcdef";
    std::string h; h.reserve(s.size() * 2);
    for (unsigned char c : s) { h += d[c >> 4]; h += d[c & 15]; }
    return h;
}

// wrap Python so failures come back as "ERR <traceback>" instead of vanishing
static std::string guarded(const std::string& body) {
    return "try:\n" + body + "\nexcept BaseException:\n    import traceback as _fllink_tb\n    _fllink_out = 'ERR ' + _fllink_tb.format_exc()\n";
}

// ---------------------------------------------------------------- hub socket (worker thread)
static std::mutex g_mx;
static std::deque<std::string> g_in, g_out;   // JSON frames
static volatile bool g_running = true;

static bool sendAll(SOCKET s, const char* p, int n) {
    while (n > 0) { int k = send(s, p, n, 0); if (k <= 0) return false; p += k; n -= k; }
    return true;
}
static bool recvAll(SOCKET s, char* p, int n) {
    while (n > 0) { int k = recv(s, p, n, 0); if (k <= 0) return false; p += k; n -= k; }
    return true;
}

static volatile int g_port;
static volatile bool g_announce;
static std::deque<std::wstring> g_opens;        // projects the hub wants opened in THIS FL
#include <shlobj.h>

// open a project exactly like dragging the .flp from Explorer onto FL (OLE drop, this FL only)
static IDropTarget* findDropTarget(HWND h) {
    auto dt = (IDropTarget*)GetPropW(h, L"OleDropTargetInterface");
    if (dt) return dt;
    IDropTarget* found = nullptr;
    EnumChildWindows(h, [](HWND c, LPARAM lp) -> BOOL {
        auto p = (IDropTarget*)GetPropW(c, L"OleDropTargetInterface");
        if (p) { *(IDropTarget**)lp = p; return FALSE; }
        return TRUE; }, (LPARAM)&found);
    return found;
}

static bool oleDropOpen(const std::wstring& path) {
    IShellItem* item = nullptr;
    if (FAILED(SHCreateItemFromParsingName(path.c_str(), nullptr, IID_PPV_ARGS(&item)))) { logf("open: bad path"); return false; }
    IDataObject* dobj = nullptr;
    HRESULT hr = item->BindToHandler(nullptr, BHID_DataObject, IID_PPV_ARGS(&dobj));
    item->Release();
    if (FAILED(hr) || !dobj) { logf("open: no data object (0x%08lx)", hr); return false; }
    IDropTarget* dt = findDropTarget(g_main);
    if (!dt) { dobj->Release(); logf("open: FL has no drop target"); return false; }
    // FL hit-tests the drop point: only use spots where FL itself is visible (not covered by
    // another window). Menu bar area first - that's where a dropped .flp means "open project".
    auto visibleSpots = [](std::vector<POINTL>& out) {
        out.clear();
        RECT r; GetWindowRect(g_main, &r);
        auto mine = [](POINT p) { HWND w = WindowFromPoint(p); return w && GetAncestor(w, GA_ROOT) == g_main; };
        for (int x = 40; x < 400 && out.size() < 3; x += 60) { POINT p = {r.left + x, r.top + 15}; if (mine(p)) out.push_back({p.x, p.y}); }
        for (int gy = 1; gy < 8 && out.size() < 6; ++gy)
            for (int gx = 1; gx < 8 && out.size() < 6; ++gx) {
                POINT p = {r.left + (r.right - r.left) * gx / 8, r.top + (r.bottom - r.top) * gy / 8};
                if (mine(p)) out.push_back({p.x, p.y});
            }
    };
    std::vector<POINTL> pts;
    visibleSpots(pts);
    if (pts.empty() || IsIconic(g_main)) {          // fully covered / minimized: bring this FL forward
        if (IsIconic(g_main)) ShowWindow(g_main, SW_RESTORE);
        // Windows only lets the foreground app hand focus over: borrow its input queue briefly
        HWND fg = GetForegroundWindow();
        DWORD fgT = fg ? GetWindowThreadProcessId(fg, nullptr) : 0, me = GetCurrentThreadId();
        bool att = fgT && fgT != me && AttachThreadInput(fgT, me, TRUE);
        SetWindowPos(g_main, HWND_TOP, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW);
        BringWindowToTop(g_main);
        SetForegroundWindow(g_main);
        if (att) AttachThreadInput(fgT, me, FALSE);
        Sleep(200);
        visibleSpots(pts);
        logf("open: FL was hidden - brought it forward (%d visible spots)", (int)pts.size());
    }
    RECT r; GetWindowRect(g_main, &r);
    bool ok = false;
    for (auto pt : pts) {
        DWORD e1 = DROPEFFECT_COPY | DROPEFFECT_MOVE | DROPEFFECT_LINK, e2 = e1, e3 = e1;
        HRESULT h1 = dt->DragEnter(dobj, MK_LBUTTON, pt, &e1);
        dt->DragOver(MK_LBUTTON, pt, &e2);
        if (e2 == DROPEFFECT_NONE) { dt->DragLeave(); logf("open: spot %ld,%ld refused (enter 0x%08lx eff %lu/%lu)", pt.x - r.left, pt.y - r.top, h1, e1, e2); continue; }
        hr = dt->Drop(dobj, 0, pt, &e3);
        logf("open: dropped at %ld,%ld hr=0x%08lx effect=%lu", pt.x - r.left, pt.y - r.top, hr, e3);
        ok = SUCCEEDED(hr); break;
    }
    dobj->Release();
    return ok;
}

// FL may ask "save changes?" before opening; make sure that dialog isn't hidden behind other windows
static DWORD g_raiseUntil;
static void raiseFlDialogs() {
    if (!g_raiseUntil || GetTickCount() > g_raiseUntil) { g_raiseUntil = 0; return; }
    EnumWindows([](HWND h, LPARAM) -> BOOL {
        DWORD pid = 0; GetWindowThreadProcessId(h, &pid);
        wchar_t cls[64] = {0}; GetClassNameW(h, cls, 63);
        if (pid == GetCurrentProcessId() && IsWindowVisible(h) && !wcscmp(cls, L"TMsgForm") && GetForegroundWindow() != h) {
            SetWindowPos(h, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW);
            SetWindowPos(h, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE);
            SetForegroundWindow(h);
            logf("open: FL asks to confirm - brought its dialog to the front");
            g_raiseUntil = 0;
        }
        return TRUE; }, 0);
}

static void dropOpen(const std::wstring& path) {
    g_raiseUntil = GetTickCount() + 6000;
    if (oleDropOpen(path)) return;
    size_t bytes = sizeof(DROPFILES) + (path.size() + 2) * sizeof(wchar_t);
    HGLOBAL hg = GlobalAlloc(GHND, bytes);
    if (!hg) return;
    auto df = (DROPFILES*)GlobalLock(hg);
    df->pFiles = sizeof(DROPFILES); df->fWide = TRUE;
    memcpy((BYTE*)df + sizeof(DROPFILES), path.c_str(), path.size() * sizeof(wchar_t));
    GlobalUnlock(hg);
    if (!PostMessageW(g_main, WM_DROPFILES, (WPARAM)hg, 0)) GlobalFree(hg);
}                    // hub port we're connected to (0 = none)

// "FLLink: <name>" in FL's title bar, name from the hub profile behind that port
static std::wstring hubName(int port) {
    char path[MAX_PATH]; char* ad = nullptr; size_t n = 0;
    if (_dupenv_s(&ad, &n, "APPDATA") || !ad) return L"";
    int prof = port - 47800;
    snprintf(path, MAX_PATH, prof <= 1 ? "%s\\FLLink\\hub.json" : "%s\\FLLink\\hub-%d.json", ad, prof);
    free(ad);
    std::string s = readFile(path);
    size_t k = s.find("\"name\"");
    if (k == std::string::npos) return L"";
    k = s.find('"', s.find(':', k) + 1);
    size_t e = s.find('"', k + 1);
    if (k == std::string::npos || e == std::string::npos) return L"";
    std::string v = s.substr(k + 1, e - k - 1);
    std::wstring w(v.size() + 1, 0);
    w.resize(MultiByteToWideChar(CP_UTF8, 0, v.c_str(), (int)v.size(), &w[0], (int)w.size()));
    return w;
}

static void titleTick() {
    static int lastPort = -1; static std::wstring name;
    if (g_port != lastPort) { lastPort = g_port; name = g_port ? hubName(g_port) : L""; }
    HWND h = g_main;
    if (!h || !IsWindow(h)) return;
    wchar_t t[512] = {0}; GetWindowTextW(h, t, 511);
    std::wstring cur = t;
    size_t p = cur.find(L"   |   FLLink");
    std::wstring base = p == std::wstring::npos ? cur : cur.substr(0, p);
    std::wstring want = base + (g_port ? L"   |   FLLink: " + (name.empty() ? std::wstring(L"connected") : name) : std::wstring(L"   |   FLLink: no hub"));
    if (want != cur) SetWindowTextW(h, want.c_str());
}

static DWORD WINAPI netThread(LPVOID) {
    WSADATA w; WSAStartup(MAKEWORD(2, 2), &w);
    const int ports[] = {47801, 47802, 47803, 47804};
    int pi = 0, fails = 0, lastGood = -1;
    { wchar_t v[16] = {0};                         // keep the hub slot (Artist/Engineer) across hot-swaps
      if (GetEnvironmentVariableW(L"FLLINK_PORT_IDX", v, 16)) { lastGood = _wtoi(v); pi = lastGood; } }
    while (g_running) {
        SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        sockaddr_in a = {}; a.sin_family = AF_INET; a.sin_port = htons((u_short)ports[pi]);
        inet_pton(AF_INET, "127.0.0.1", &a.sin_addr);
        if (connect(s, (sockaddr*)&a, sizeof a) != 0) {
            closesocket(s);
            if (++fails % 20 == 1) logf("hub not reachable on %d (is FLLink Hub running?)", ports[pi]);
            // stay on the slot we had (hub restarting); only wander if we never connected
            if (lastGood < 0 || fails > 60) pi = (pi + 1) % 4; else pi = lastGood;
            Sleep(1000); continue;
        }
        int one = 1; setsockopt(s, IPPROTO_TCP, TCP_NODELAY, (char*)&one, sizeof one);
        u_long nb = 1; ioctlsocket(s, FIONBIO, &nb);
        logf("connected to hub on port %d", ports[pi]);
        g_port = ports[pi];
        lastGood = pi;
        { wchar_t v[16]; swprintf_s(v, L"%d", pi); SetEnvironmentVariableW(L"FLLINK_PORT_IDX", v); }
        fails = 0;
        DWORD connectedAt = GetTickCount();
        bool busy = false;
        { std::lock_guard<std::mutex> l(g_mx); g_in.push_back("{\"t\":\"__connected\"}"); }
        g_announce = true;                         // tell the hub which project this FL has open
        std::string rbuf;
        bool alive = true;
        while (g_running && alive) {
            // write
            std::deque<std::string> outs;
            { std::lock_guard<std::mutex> l(g_mx); outs.swap(g_out); }
            if (!outs.empty()) {
                nb = 0; ioctlsocket(s, FIONBIO, &nb);
                for (auto& f : outs) {
                    unsigned n = (unsigned)f.size();
                    unsigned char hdr[4] = {(unsigned char)(n >> 24), (unsigned char)(n >> 16), (unsigned char)(n >> 8), (unsigned char)n};
                    if (!sendAll(s, (char*)hdr, 4) || !sendAll(s, f.data(), (int)n)) { alive = false; break; }
                }
                nb = 1; ioctlsocket(s, FIONBIO, &nb);
            }
            // read
            char buf[65536];
            for (;;) {
                int k = recv(s, buf, sizeof buf, 0);
                if (k > 0) { rbuf.append(buf, k); continue; }
                if (k == 0) alive = false;
                else if (WSAGetLastError() != WSAEWOULDBLOCK) alive = false;
                break;
            }
            while (rbuf.size() >= 4) {
                unsigned n = ((unsigned char)rbuf[0] << 24) | ((unsigned char)rbuf[1] << 16) | ((unsigned char)rbuf[2] << 8) | (unsigned char)rbuf[3];
                if (rbuf.size() < 4 + n) break;
                std::string f = rbuf.substr(4, n);
                rbuf.erase(0, 4 + n);
                if (f.find("\"t\":\"busy\"") != std::string::npos) { busy = true; alive = false; break; }
                if (f.find("\"t\":\"open\"") != std::string::npos) {       // {"t":"open","hex":"<utf-16le hex>"}
                    size_t k = f.find("\"hex\":\""); std::wstring p;
                    if (k != std::string::npos) {
                        k += 7;
                        for (size_t e = f.find('"', k); k + 4 <= e; k += 4) {
                            auto hv = [](char c) { return c <= '9' ? c - '0' : (c | 32) - 'a' + 10; };
                            p += (wchar_t)(hv(f[k]) << 4 | hv(f[k + 1]) | hv(f[k + 2]) << 12 | hv(f[k + 3]) << 8);
                        }
                    }
                    if (!p.empty()) { std::lock_guard<std::mutex> l(g_mx); g_opens.push_back(p); }
                    continue;
                }
                std::lock_guard<std::mutex> l(g_mx); g_in.push_back(f);
            }
            if (alive) Sleep(5);
        }
        closesocket(s);
        g_port = 0;
        { std::lock_guard<std::mutex> l(g_mx); g_in.push_back("{\"t\":\"__disconnected\"}"); g_out.clear(); }
        if (busy || GetTickCount() - connectedAt < 3000) { pi = (pi + 1) % 4; lastGood = -1; }   // another FL has this hub
        logf("hub connection closed%s", busy ? " (busy, trying next port)" : "");
        Sleep(busy ? 200 : 1000);
    }
    return 0;
}

// ---------------------------------------------------------------- start FL's Python
// FL only starts Python when a script needs it. Its loader (in FLEngine_x64.dll) takes no
// arguments, returns a bool and returns at once if Python is already up. We find it as the
// function that does  lea rcx, [L"Python312"]  and call it on the UI thread, like FL does.
static void* findFlPythonInit() {
    HMODULE eng = GetModuleHandleA("FLEngine_x64.dll");
    if (!eng) return nullptr;
    BYTE* base = (BYTE*)eng;
    auto nt = (IMAGE_NT_HEADERS*)(base + ((IMAGE_DOS_HEADER*)base)->e_lfanew);
    auto sec = IMAGE_FIRST_SECTION(nt);
    const wchar_t pat[] = L"Python312";
    std::vector<BYTE*> strs;
    for (int i = 0; i < nt->FileHeader.NumberOfSections; ++i) {
        BYTE* p = base + sec[i].VirtualAddress; size_t n = sec[i].Misc.VirtualSize;
        for (size_t k = 0; k + sizeof pat <= n; k += 2)
            if (!memcmp(p + k, pat, sizeof pat)) strs.push_back(p + k);
    }
    for (int i = 0; i < nt->FileHeader.NumberOfSections; ++i) {
        if (!(sec[i].Characteristics & IMAGE_SCN_MEM_EXECUTE)) continue;
        BYTE* p = base + sec[i].VirtualAddress; size_t n = sec[i].Misc.VirtualSize;
        for (size_t k = 0; k + 7 <= n; ++k) {
            if (p[k] != 0x48 || p[k + 1] != 0x8D || p[k + 2] != 0x0D) continue;
            BYTE* tgt = p + k + 7 + *(int32_t*)(p + k + 3);
            for (BYTE* s : strs) if (s == tgt) {
                DWORD64 ib = 0;
                auto f = RtlLookupFunctionEntry((DWORD64)(p + k), &ib, nullptr);
                if (!f) continue;
                BYTE* fn = (BYTE*)ib + f->BeginAddress;
                if (fn[0] == 0x48 && fn[1] == 0x83 && fn[2] == 0xEC) return fn;   // sub rsp, imm8
            }
        }
    }
    return nullptr;
}

static bool startFlPython() {
    static bool tried;
    if (tried) return false;
    tried = true;
    void* fn = findFlPythonInit();
    if (!fn) { logf("FL's Python loader not found (FL version changed?)"); return false; }
    logf("starting FL's Python (loader at FLEngine+0x%llx)", (unsigned long long)((BYTE*)fn - (BYTE*)GetModuleHandleA("FLEngine_x64.dll")));
    char ok = ((char (*)(void))fn)();
    logf("FL's Python loader returned %d", (int)ok);
    return ok != 0;
}

struct PyMethodDefLite { const char* name; void* meth; int flags; const char* doc; };
static bool memmem_ok(BYTE* p, size_t k) {   // "addEffect" must appear just before "ilmcp"
    size_t lo = k > 64 ? k - 64 : 0;
    for (size_t j = lo; j + 9 <= k; ++j) if (!memcmp(p + j, "addEffect", 9)) return true;
    return false;
}

// ---------------------------------------------------------------- ilmcp
// FL 26 ships a C module "ilmcp" (addEffect/addChannel/removeChannel/runPRScript...) for its AI
// assistant, registered only in the assistant's interpreter. Its PyModuleDef is static in
// FLEngine; we find it via its m_name pointer, check every method's callback is wired, and
// create the module in our interpreter as sys.modules["ilmcp"].
static void* findIlmcpDef(std::string& why) {
    HMODULE eng = GetModuleHandleA("FLEngine_x64.dll");
    if (!eng) { why = "no FLEngine"; return nullptr; }
    BYTE* base = (BYTE*)eng;
    auto nt = (IMAGE_NT_HEADERS*)(base + ((IMAGE_DOS_HEADER*)base)->e_lfanew);
    auto sec = IMAGE_FIRST_SECTION(nt);
    static const char nm[] = "addEffect\0H";  // the name string sits in code, after the method names
    BYTE* name = nullptr;
    for (int i = 0; i < nt->FileHeader.NumberOfSections && !name; ++i) {
        BYTE* p = base + sec[i].VirtualAddress; size_t n = sec[i].Misc.VirtualSize;
        for (size_t k = 0; k + 6 <= n; ++k)
            if (!memcmp(p + k, "ilmcp\0", 6) && k > 64 && memmem_ok(p, k)) { name = p + k; break; }
    }
    if (!name) { why = "name not found"; return nullptr; }
    for (int i = 0; i < nt->FileHeader.NumberOfSections; ++i) {
        if (sec[i].Characteristics & IMAGE_SCN_MEM_EXECUTE) continue;
        BYTE* p = base + sec[i].VirtualAddress; size_t n = sec[i].Misc.VirtualSize;
        for (size_t k = 40; k + 8 <= n; k += 8)
            if (*(BYTE**)(p + k) == name) {
                BYTE* def = p + k - 40;
                PyMethodDefLite* m = *(PyMethodDefLite**)(def + 64);
                if (!m) continue;
                for (; m->name; ++m) {
                    if (strcmp(m->name, "addEffect") && strcmp(m->name, "addChannel") && strcmp(m->name, "removeChannel")) continue;
                    BYTE* fn = (BYTE*)m->meth;
                    if (fn[0] == 0x48 && fn[1] == 0x83 && fn[2] == 0xEC && fn[4] == 0x48 && fn[5] == 0x8B && fn[6] == 0x05) {
                        void** g = (void**)(fn + 11 + *(int32_t*)(fn + 7));
                        if (!*g || !*(void**)*g) { why = std::string("callback not wired: ") + m->name; return nullptr; }
                    }
                }
                return def;
            }
    }
    why = "module def not found";
    return nullptr;
}

// All of FL's script modules are static PyModuleDefs in FLEngine. Find them by m_name (one pass).
static const char* FL_MODS[] = {"channels", "mixer", "patterns", "playlist", "plugins", "transport",
                                "general", "ui", "arrangement", "screen", "launchMapPages"};
static void* g_defs[sizeof FL_MODS / sizeof *FL_MODS];
static void findFlDefs() {
    static bool done; if (done) return; done = true;
    BYTE* base = (BYTE*)GetModuleHandleA("FLEngine_x64.dll");
    if (!base) return;
    auto nt = (IMAGE_NT_HEADERS*)(base + ((IMAGE_DOS_HEADER*)base)->e_lfanew);
    auto sec = IMAGE_FIRST_SECTION(nt);
    BYTE* lo = base; BYTE* hi = base + nt->OptionalHeader.SizeOfImage;
    for (int i = 0; i < nt->FileHeader.NumberOfSections; ++i) {
        if (sec[i].Characteristics & IMAGE_SCN_MEM_EXECUTE) continue;
        BYTE* p = base + sec[i].VirtualAddress; size_t n = sec[i].Misc.VirtualSize;
        for (size_t k = 40; k + 8 <= n; k += 8) {
            BYTE* v = *(BYTE**)(p + k);
            if (v < lo || v + 16 > hi) continue;
            BYTE* d = p + k - 40;
            BYTE* meth = *(BYTE**)(d + 64);                       // m_methods must point into FLEngine
            if (meth && (meth < lo || meth >= hi)) continue;
            if (*(void**)(d + 16)) continue;                       // m_init is always NULL in a def
            for (size_t m = 0; m < sizeof FL_MODS / sizeof *FL_MODS; ++m) {
                size_t L = strlen(FL_MODS[m]);
                if (!g_defs[m] && !memcmp(v, FL_MODS[m], L + 1)) g_defs[m] = d;
            }
        }
    }
}

static std::string pyErrText() {
    void* e = py.ErrGetRaised();
    if (!e) return "?";
    void* s = py.ObjStr(e); std::string t = "?";
    if (s) { const char* u = py.AsUTF8(s); if (u) t = u; py.DecRef(s); }
    py.DecRef(e); py.ErrClear(); return t;
}

// create a module from a static def in the current interpreter and put it in sys.modules
static std::string createModule(const char* name, void* def) {
    void* mod = py.ModCreate2(def, 1013);
    if (!mod) {
        std::string e1 = pyErrText();
        std::string s = std::string("import types as _fllink_t\n_fllink_spec = _fllink_t.SimpleNamespace(name='") + name +
                        "', origin='FLEngine', loader=None, submodule_search_locations=None, parent='', has_location=False, cached=None)\n";
        py.Run(s.c_str());
        void* mainm = py.AddModule("__main__");
        void* spec = mainm ? py.GetAttr(mainm, "_fllink_spec") : nullptr;
        if (!spec) { py.ErrClear(); return std::string(name) + ": " + e1; }
        mod = py.FromSpec2(def, spec, 1013);
        py.DecRef(spec);
        if (!mod) return std::string(name) + ": " + pyErrText();
        if (py.ExecDef(mod, def) != 0) { std::string e3 = pyErrText(); py.DecRef(mod); return std::string(name) + ": " + e3; }
    }
    py.DictSet(py.ModDict(), name, mod);
    py.DecRef(mod);
    return "";
}

static std::string ensureFlModules() {
    findFlDefs();
    std::string made, bad;
    void* md = py.ModDict();
    for (size_t m = 0; m < sizeof FL_MODS / sizeof *FL_MODS; ++m) {
        void* have = py.GetAttr(md, "get") ? nullptr : nullptr; py.ErrClear(); (void)have;
        std::string chk = std::string("import sys as _s\n_fllink_has = '") + FL_MODS[m] + "' in _s.modules\n";
        py.Run(chk.c_str());
        void* mainm = py.AddModule("__main__");
        void* h = mainm ? py.GetAttr(mainm, "_fllink_has") : nullptr;
        bool has = h && py.ObjStr && std::string(py.AsUTF8(py.ObjStr(h)) ? py.AsUTF8(py.ObjStr(h)) : "") == "True";
        if (h) py.DecRef(h); else py.ErrClear();
        if (has) continue;
        if (!g_defs[m]) { bad += std::string(FL_MODS[m]) + "(not found) "; continue; }
        std::string r = createModule(FL_MODS[m], g_defs[m]);
        if (r.empty()) made += std::string(FL_MODS[m]) + " "; else bad += r + " ";
    }
    return "FL modules created: [" + made + "] failed: [" + bad + "]";
}

static std::string enableIlmcp() {
    std::string why;
    void* def = findIlmcpDef(why);
    if (!def) return "ilmcp unavailable: " + why;
    auto errText = []() -> std::string {
        void* e = py.ErrGetRaised();
        if (!e) return "?";
        void* s = py.ObjStr(e); std::string t = "?";
        if (s) { const char* u = py.AsUTF8(s); if (u) t = u; py.DecRef(s); }
        py.DecRef(e); py.ErrClear(); return t;
    };
    void* mod = py.ModCreate2(def, 1013);
    std::string how = "create";
    if (!mod) {
        std::string e1 = errText();
        // multi-phase module: needs a spec object with .name
        py.Run("import types as _fllink_t\n_fllink_spec = _fllink_t.SimpleNamespace(name='ilmcp', origin='FLEngine', loader=None, submodule_search_locations=None, parent='', has_location=False, cached=None)\n");
        void* mainm = py.AddModule("__main__");
        void* spec = mainm ? py.GetAttr(mainm, "_fllink_spec") : nullptr;
        if (!spec) { py.ErrClear(); return "ilmcp: create failed (" + e1 + "), no spec"; }
        mod = py.FromSpec2(def, spec, 1013);
        py.DecRef(spec);
        if (!mod) return "ilmcp: create failed (" + e1 + "), spec failed (" + errText() + ")";
        if (py.ExecDef(mod, def) != 0) { std::string e3 = errText(); py.DecRef(mod); return "ilmcp: exec failed (" + e3 + ")"; }
        how = "spec";
    }
    py.DictSet(py.ModDict(), "ilmcp", mod);
    py.DecRef(mod);
    return "ilmcp enabled (" + how + ")";
}

// ---------------------------------------------------------------- project file tracking
// FL's title doesn't show the project and its MRU is only written on exit, so we watch FL
// opening/saving .flp files (CreateFileW import hook) and tell the hub the exact path.
typedef HANDLE (WINAPI* CreateFileW_t)(LPCWSTR, DWORD, DWORD, LPSECURITY_ATTRIBUTES, DWORD, DWORD, HANDLE);
static CreateFileW_t g_realCF;

static std::string jsonStr(const std::wstring& w) {
    int n = WideCharToMultiByte(CP_UTF8, 0, w.c_str(), (int)w.size(), nullptr, 0, nullptr, nullptr);
    std::string u(n, 0);
    WideCharToMultiByte(CP_UTF8, 0, w.c_str(), (int)w.size(), &u[0], n, nullptr, nullptr);
    std::string o = "\"";
    for (char c : u) { if (c == '"' || c == '\\') o += '\\'; if ((unsigned char)c >= 0x20) o += c; }
    return o + "\"";
}

static std::wstring lastFlp() {
    wchar_t v[1024] = {0};
    return GetEnvironmentVariableW(L"FLLINK_LASTFLP", v, 1024) ? std::wstring(v) : std::wstring();
}

static void noteFlp(LPCWSTR name, bool write, const char* how);
static HANDLE WINAPI myCreateFileW(LPCWSTR name, DWORD acc, DWORD share, LPSECURITY_ATTRIBUTES sa, DWORD disp, DWORD fl, HANDLE tpl) {
    HANDLE h = g_realCF(name, acc, share, sa, disp, fl, tpl);
    if (h != INVALID_HANDLE_VALUE) noteFlp(name, (acc & GENERIC_WRITE) != 0, "CreateFileW");
    if (h != INVALID_HANDLE_VALUE && name && false) {
        size_t L = wcslen(name);
        if (L > 4 && !_wcsicmp(name + L - 4, L".flp")) {
            std::wstring w(name);
            std::wstring lw = w; for (auto& c : lw) c = towlower(c);
            if (lw.find(L"\\backup\\") == std::wstring::npos) {
                SetEnvironmentVariableW(L"FLLINK_LASTFLP", w.c_str());   // survives hot-swaps
                std::string msg = "{\"t\":\"flp\",\"path\":" + jsonStr(w) + ",\"write\":" + ((acc & GENERIC_WRITE) ? "true" : "false") + "}";
                std::lock_guard<std::mutex> l(g_mx);
                g_out.push_back(msg);
            }
        }
    }
    return h;
}

// FL may save via temp file + rename: watch renames/replaces/copies that produce a .flp too
static void noteFlp(LPCWSTR name, bool write, const char* how) {
    if (!name) return;
    size_t L = wcslen(name);
    if (L <= 4 || _wcsicmp(name + L - 4, L".flp")) return;
    std::wstring w(name), lw = w; for (auto& c : lw) c = towlower(c);
    if (lw.find(L"\\backup\\") != std::wstring::npos) return;
    SetEnvironmentVariableW(L"FLLINK_LASTFLP", w.c_str());
    std::string msg = "{\"t\":\"flp\",\"path\":" + jsonStr(w) + ",\"write\":" + (write ? "true" : "false") + "}";
    { std::lock_guard<std::mutex> l(g_mx); g_out.push_back(msg); }
    static int n; if (n++ < 20) logf("flp %s (%s)", write ? "write" : "read", how);
}
typedef BOOL (WINAPI* MoveFileExW_t)(LPCWSTR, LPCWSTR, DWORD);
typedef BOOL (WINAPI* MoveFileW_t)(LPCWSTR, LPCWSTR);
typedef BOOL (WINAPI* ReplaceFileW_t)(LPCWSTR, LPCWSTR, LPCWSTR, DWORD, LPVOID, LPVOID);
typedef BOOL (WINAPI* CopyFileW_t)(LPCWSTR, LPCWSTR, BOOL);
static MoveFileExW_t g_realMvEx; static MoveFileW_t g_realMv; static ReplaceFileW_t g_realRp; static CopyFileW_t g_realCp;
static BOOL WINAPI myMoveFileExW(LPCWSTR a, LPCWSTR b, DWORD f) { BOOL r = g_realMvEx(a, b, f); if (r) noteFlp(b, true, "MoveFileExW"); return r; }
static BOOL WINAPI myMoveFileW(LPCWSTR a, LPCWSTR b) { BOOL r = g_realMv(a, b); if (r) noteFlp(b, true, "MoveFileW"); return r; }
static BOOL WINAPI myReplaceFileW(LPCWSTR a, LPCWSTR b, LPCWSTR c, DWORD f, LPVOID x, LPVOID y) { BOOL r = g_realRp(a, b, c, f, x, y); if (r) noteFlp(a, true, "ReplaceFileW"); return r; }
static BOOL WINAPI myCopyFileW(LPCWSTR a, LPCWSTR b, BOOL f) { BOOL r = g_realCp(a, b, f); if (r) noteFlp(b, true, "CopyFileW"); return r; }

// generic IAT patch: replace slots pointing at 'real' (or at an older fllink_core copy's hook)
static int patchIat(HMODULE mod, const char* fname, void* real, void* mine) {
    if (!mod || !real) return 0;
    BYTE* base = (BYTE*)mod;
    auto nt = (IMAGE_NT_HEADERS*)(base + ((IMAGE_DOS_HEADER*)base)->e_lfanew);
    auto& dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    if (!dir.VirtualAddress) return 0;
    int n = 0;
    for (auto d = (IMAGE_IMPORT_DESCRIPTOR*)(base + dir.VirtualAddress); d->Name; ++d) {
        auto names = (IMAGE_THUNK_DATA*)(base + (d->OriginalFirstThunk ? d->OriginalFirstThunk : d->FirstThunk));
        for (auto t = (IMAGE_THUNK_DATA*)(base + d->FirstThunk); t->u1.Function; ++t, ++names) {
            void** slot = (void**)&t->u1.Function;
            bool byName = false;
            if (d->OriginalFirstThunk && !(names->u1.Ordinal & IMAGE_ORDINAL_FLAG)) {
                auto ibn = (IMAGE_IMPORT_BY_NAME*)(base + names->u1.AddressOfData);
                byName = !strcmp((const char*)ibn->Name, fname);
            }
            if (*slot != real && !byName) continue;
            if (*slot == mine) continue;
            DWORD old; VirtualProtect(slot, sizeof(void*), PAGE_READWRITE, &old);
            *slot = mine; VirtualProtect(slot, sizeof(void*), old, &old); ++n;
        }
    }
    return n;
}

static int hookIat(HMODULE mod, void* real, void* mine) {
    if (!mod) return 0;
    BYTE* base = (BYTE*)mod;
    auto nt = (IMAGE_NT_HEADERS*)(base + ((IMAGE_DOS_HEADER*)base)->e_lfanew);
    auto& dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
    if (!dir.VirtualAddress) return 0;
    int n = 0;
    for (auto d = (IMAGE_IMPORT_DESCRIPTOR*)(base + dir.VirtualAddress); d->Name; ++d) {
        for (auto t = (IMAGE_THUNK_DATA*)(base + d->FirstThunk); t->u1.Function; ++t) {
            void** slot = (void**)&t->u1.Function;
            bool ours = false;                     // an older fllink_core copy's hook -> replace it
            HMODULE owner = nullptr; wchar_t fn[MAX_PATH] = {0};
            if (GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT, (LPCWSTR)*slot, &owner)
                && GetModuleFileNameW(owner, fn, MAX_PATH) && wcsstr(fn, L"fllink_core") && *slot != (void*)myCreateFileW) ours = true;
            if (*slot != real && !ours) continue;
            DWORD old; VirtualProtect(slot, sizeof(void*), PAGE_READWRITE, &old);
            if (!g_realCF) g_realCF = (CreateFileW_t)real;
            *slot = mine; VirtualProtect(slot, sizeof(void*), old, &old); ++n;
        }
    }
    return n;
}

static void installFileHook() {
    void* real = (void*)GetProcAddress(GetModuleHandleA("kernel32.dll"), "CreateFileW");
    void* realKb = (void*)GetProcAddress(GetModuleHandleA("kernelbase.dll"), "CreateFileW");
    int n = 0;
    for (HMODULE m : {GetModuleHandleA("FLEngine_x64.dll"), GetModuleHandleW(nullptr)}) {
        n += hookIat(m, real, (void*)myCreateFileW);
        if (realKb) n += hookIat(m, realKb, (void*)myCreateFileW);
    }
    if (!g_realCF) g_realCF = (CreateFileW_t)real;
    HMODULE k32 = GetModuleHandleA("kernel32.dll");
    g_realMvEx = (MoveFileExW_t)GetProcAddress(k32, "MoveFileExW");
    g_realMv = (MoveFileW_t)GetProcAddress(k32, "MoveFileW");
    g_realRp = (ReplaceFileW_t)GetProcAddress(k32, "ReplaceFileW");
    g_realCp = (CopyFileW_t)GetProcAddress(k32, "CopyFileW");
    int m = 0;
    for (HMODULE md : {GetModuleHandleA("FLEngine_x64.dll"), GetModuleHandleW(nullptr)}) {
        m += patchIat(md, "MoveFileExW", (void*)g_realMvEx, (void*)myMoveFileExW);
        m += patchIat(md, "MoveFileW", (void*)g_realMv, (void*)myMoveFileW);
        m += patchIat(md, "ReplaceFileW", (void*)g_realRp, (void*)myReplaceFileW);
        m += patchIat(md, "CopyFileW", (void*)g_realCp, (void*)myCopyFileW);
        n += patchIat(md, "CreateFileW", (void*)real, (void*)myCreateFileW);
    }
    logf("project file hook: %d create + %d rename/copy slot(s)", n, m);
}

// ---------------------------------------------------------------- UI-thread tick
static bool g_bridge = false, g_dead = false;
static int g_errs = 0;

static void startBridge() {
    static int waits;
    if (!loadPy() || !py.IsInit()) {
        if (waits++ >= 2) startFlPython();          // ~3 s after FL's UI is up
        if (!loadPy() || !py.IsInit()) { if (waits % 30 == 1) logf("waiting for FL's Python to start"); return; }
        logf("FL's Python is up (thread state attached: %s)", py.Unchecked() ? "yes" : "no");
    }

    std::string dev = readFile(std::string(g_dir) + "\\device_FLLink.py");
    std::string br = readFile(std::string(g_dir) + "\\bridge.py");
    if (dev.empty() || br.empty()) { logf("device_FLLink.py / bridge.py missing next to the DLL"); g_dead = true; return; }
    {
        // a hot-swapped copy keeps the interpreter the previous copy used
        if (!g_interp) {
            wchar_t v[32] = {0};
            if (GetEnvironmentVariableW(L"FLLINK_INTERP", v, 32)) g_interp = (void*)_wcstoui64(v, nullptr, 16);
        }
        PyEnter e;
        if (!e.ok) return;
        g_interp = py.TsInterp(py.Unchecked());
        { wchar_t v[32]; swprintf_s(v, L"%llx", (unsigned long long)g_interp); SetEnvironmentVariableW(L"FLLINK_INTERP", v); }
        logf("%s", ensureFlModules().c_str());
        logf("%s", enableIlmcp().c_str());
    }
    // FL normally puts <FL>\Shared\Python\Lib on sys.path; when we start its Python ourselves it may not
    std::string flLib;
    { char exe[MAX_PATH] = {0}; GetModuleFileNameA(nullptr, exe, MAX_PATH); std::string s(exe); size_t k = s.find_last_of('\\');
      if (k != std::string::npos) flLib = s.substr(0, k) + "\\Shared\\Python\\Lib"; }
    std::string body = "    import sys as _fls\n"
                       "    _flp = bytes.fromhex('" + hexOf(flLib) + "').decode('utf-8')\n"
                       "    if _flp and _flp not in _fls.path: _fls.path.insert(0, _flp)\n"
                       "    _fllink_src = bytes.fromhex('" + hexOf(dev) + "').decode('utf-8')\n"
                       "    exec(compile(bytes.fromhex('" + hexOf(br) + "').decode('utf-8'), 'bridge.py', 'exec'), globals())";
    std::string r = runPy(guarded(body));
    if (r.empty()) r = "(no result) " + runRaw("import sys as _s\n_fllink_out = 'interp mods: ' + ' '.join(k for k in ('channels','mixer','ilmcp') if k in _s.modules) + ' | fllink names: ' + ' '.join(k for k in globals() if k.startswith('_fllink'))\n");
    if (r != "bridge ready") { logf("bridge failed:\n%s", r.c_str()); if (++g_errs > 3) g_dead = true; return; }
    // device logs go to the hub (FL's sandbox blocks files)
    runPy(guarded("    _fllink_dev.log = lambda *a: _fllink_dev.S.outbox.append(_fllink_json.dumps({'t': 'log', 'msg': ' '.join(str(x) for x in a)}))\n    _fllink_out = 'ok'"));
    g_bridge = true;
    logf("bridge ready - FLLink sync running inside FL");
    installFileHook();
    CreateThread(nullptr, 0, netThread, nullptr, 0, nullptr);
}

// dev hook: eval.py next to the DLL runs once inside FL (main interpreter); the script sets
// _fllink_out, which is written to eval.out. Lets us inspect/reload without restarting FL.
static void dropOpen(const std::wstring& path);
static void devOpen() {
    char nm[64]; snprintf(nm, sizeof nm, "\\open-%lu.txt", GetCurrentProcessId());
    std::string p = std::string(g_dir) + nm;
    std::string s = readFile(p);
    if (s.empty()) return;
    DeleteFileA(p.c_str());
    while (!s.empty() && (s.back() == '\n' || s.back() == '\r')) s.pop_back();
    std::wstring w(s.size() + 1, 0);
    w.resize(MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), &w[0], (int)w.size()));
    logf("dev open request"); dropOpen(w);
}
static void devHook() {
    devOpen();
    char nm[64]; snprintf(nm, sizeof nm, "\\eval-%lu", GetCurrentProcessId());
    std::string path = std::string(g_dir) + nm + ".py";
    std::string src = readFile(path);
    if (src.empty()) return;
    DeleteFileA(path.c_str());
    std::string body = "    _fllink_out = ''\n    exec(compile(bytes.fromhex('" + hexOf(src) + "').decode('utf-8'), 'eval.py', 'exec'), globals())";
    std::string r = runPy(guarded(body));
    FILE* f = nullptr;
    if (fopen_s(&f, (std::string(g_dir) + nm + ".out").c_str(), "wb") == 0 && f) { fwrite(r.data(), 1, r.size(), f); fclose(f); }
}

// live update: a newer fllink_core loaded into this FL signals this event; we stop and let it run
static HANDLE g_stopEvt;
static HWND g_own;

static void CALLBACK onTimer(HWND, UINT, UINT_PTR, DWORD) {
    if (g_stopEvt && WaitForSingleObject(g_stopEvt, 0) == WAIT_OBJECT_0) {
        KillTimer(g_own, TIMER_ID);
        g_running = false;
        g_dead = true;
        logf("newer fllink_core took over - this copy stopped");
        return;
    }
    if (g_dead) return;
    { static int n; if (g_bridge && ++n % 25 == 0) { devHook(); titleTick(); } }
    raiseFlDialogs();
    if (!g_bridge) { static int n; if (++n % 50 == 1) startBridge(); return; }
    if (g_announce) {
        g_announce = false;
        std::wstring lf = lastFlp();
        if (!lf.empty()) {
            std::lock_guard<std::mutex> l(g_mx);
            g_out.push_back("{\"t\":\"flp\",\"path\":" + jsonStr(lf) + ",\"write\":false,\"current\":true}");
        }
    }
    std::wstring openPath;
    { std::lock_guard<std::mutex> l(g_mx); if (!g_opens.empty()) { openPath = g_opens.front(); g_opens.pop_front(); } }
    if (!openPath.empty()) { logf("opening project from hub"); dropOpen(openPath); }
    std::string in;
    { std::lock_guard<std::mutex> l(g_mx);
      while (!g_in.empty()) { in += g_in.front(); in += '\n'; g_in.pop_front(); } }
    std::string out = runPy(guarded("    _fllink_out = _fllink_ext('" + hexOf(in) + "')"));
    if (out == "SKIP") return;
    if (out.rfind("ERR ", 0) == 0) { if (++g_errs <= 5) logf("tick error:\n%s", out.c_str()); return; }
    if (out.empty()) return;
    std::lock_guard<std::mutex> l(g_mx);
    size_t p = 0;
    while (p < out.size()) {
        size_t e = out.find('\n', p);
        if (e == std::string::npos) e = out.size();
        if (e > p) g_out.push_back(out.substr(p, e - p));
        p = e + 1;
    }
}

// Our own message-only window, created ON FL's UI thread: FL recreates its main window during
// startup (which kills timers bound to it), but never touches this one.
static LRESULT CALLBACK ownProc(HWND h, UINT msg, WPARAM w, LPARAM l) { return DefWindowProcW(h, msg, w, l); }

static void createOwn() {
    if (g_own) return;
    WNDCLASSW wc = {}; wc.lpfnWndProc = ownProc; wc.hInstance = GetModuleHandleW(nullptr); wc.lpszClassName = L"FLLinkCoreWnd";
    RegisterClassW(&wc);   // fails harmlessly if an older copy registered it (different wndproc is fine: DefWindowProc)
    g_own = CreateWindowExW(0, L"FLLinkCoreWnd", L"", 0, 0, 0, 0, 0, HWND_MESSAGE, nullptr, wc.hInstance, nullptr);
    SetTimer(g_own, TIMER_ID, 20, onTimer);
    logf("UI-thread timer set (thread %lu)", GetCurrentThreadId());
}

static LRESULT CALLBACK hookProc(HWND h, UINT msg, WPARAM w, LPARAM l) {
    if (msg == WM_FLLINK_INIT) { createOwn(); return 0; }
    return CallWindowProcW(g_oldProc, h, msg, w, l);
}

static BOOL CALLBACK findMain(HWND h, LPARAM) {
    DWORD pid = 0; GetWindowThreadProcessId(h, &pid);
    if (pid != GetCurrentProcessId() || !IsWindowVisible(h) || GetWindow(h, GW_OWNER)) return TRUE;
    wchar_t cls[128] = {0}; GetClassNameW(h, cls, 127);
    if (!wcscmp(cls, L"TFruityLoopsMainForm")) { g_main = h; return FALSE; }
    return TRUE;
}

static bool g_older;
static DWORD WINAPI boot(LPVOID) {
    if (g_older) { Sleep(1500); ResetEvent(g_stopEvt); }   // older copy has stopped by now
    for (int i = 0; i < 600 && !g_main; ++i) { EnumWindows(findMain, 0); if (!g_main) Sleep(500); }
    if (!g_main) { logf("FL main window not found"); return 0; }
    // FL may recreate its main window while starting: keep re-hooking until our window exists
    for (int i = 0; i < 240 && !g_own; ++i) {
        g_main = nullptr; EnumWindows(findMain, 0);
        if (g_main) {
            if ((WNDPROC)GetWindowLongPtrW(g_main, GWLP_WNDPROC) != hookProc)
                g_oldProc = (WNDPROC)SetWindowLongPtrW(g_main, GWLP_WNDPROC, (LONG_PTR)hookProc);
            PostMessageW(g_main, WM_FLLINK_INIT, 0, 0);
        }
        Sleep(500);
    }
    if (!g_own) logf("could not reach FL's UI thread");
    return 0;
}

BOOL APIENTRY DllMain(HMODULE h, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(h);
        wchar_t ev[64]; swprintf_s(ev, L"Local\\FLLinkCoreStop_%lu", GetCurrentProcessId());
        g_stopEvt = CreateEventW(nullptr, TRUE, FALSE, ev);
        bool older = GetLastError() == ERROR_ALREADY_EXISTS;
        bool dup = false;
        GetModuleFileNameA(h, g_dir, MAX_PATH);
        char* s = strrchr(g_dir, '\\'); if (s) *s = 0;
        snprintf(g_logPath, MAX_PATH, "%s\\core.log", g_dir);  // shared by all FL copies (pid in each line)
        if (dup) return TRUE;
        logf("fllink_core attached%s", older ? " (taking over from an older copy)" : "");
        if (older) { g_older = true; SetEvent(g_stopEvt); }
        CreateThread(nullptr, 0, boot, nullptr, 0, nullptr);
    }
    return TRUE;
}
