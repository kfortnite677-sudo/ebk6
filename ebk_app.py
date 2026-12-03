import os
import sys
import re
import json
import glob
import stat
import time
import base64
import ctypes
import threading
import subprocess

try:
    import winreg
except ImportError:  # lets the file be imported and tested off Windows
    winreg = None

CNW = 0x08000000  # CREATE_NO_WINDOW
TASK = "EBK Tweaking Software"
APPDIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "EBK")
SETTINGS_FILE = os.path.join(APPDIR, "settings.json")
STATE_FILE = os.path.join(APPDIR, "state.json")
DEFAULTS = {"intro": True, "motion": True}
LOCK = threading.RLock()


def resource(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def run(cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, creationflags=CNW)


def ps(script, timeout=60):
    script = "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    return run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-EncodedCommand", enc], timeout)


def q(s):
    return "'" + s.replace("'", "''") + "'"


def fmt(n):
    gb = n / 1e9
    if gb >= 1:
        return "%.1f GB" % gb
    if n >= 1e6:
        return "%.0f MB" % (n / 1e6)
    return "%.0f KB" % (n / 1e3)


# ---------------------------------------------------------------- settings
def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k in DEFAULTS:
            if k in data:
                s[k] = bool(data[k])
    except Exception:
        pass
    return s


def save_settings(s):
    os.makedirs(APPDIR, exist_ok=True)
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump({k: bool(s.get(k, DEFAULTS[k])) for k in DEFAULTS}, f)


# ------------------------------------------------- state: backups + what EBK applied
ST = None


def state():
    global ST
    if ST is None:
        ST = {"backup": {}, "applied": {}}
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            ST["backup"] = d.get("backup", {})
            ST["applied"] = d.get("applied", {})
        except Exception:
            pass
    return ST


def save_state():
    os.makedirs(APPDIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state(), f)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- registry layer
KT = {}
H = {}
if winreg:
    KT = {"dword": winreg.REG_DWORD, "qword": winreg.REG_QWORD, "sz": winreg.REG_SZ,
          "esz": winreg.REG_EXPAND_SZ, "bin": winreg.REG_BINARY}
    H = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER}
WOW = (winreg.KEY_WOW64_64KEY if winreg else 0)


def rread(h, p, n):
    try:
        k = winreg.OpenKey(H[h], p, 0, winreg.KEY_READ | WOW)
    except OSError:
        return None
    try:
        return winreg.QueryValueEx(k, n)
    except OSError:
        return None
    finally:
        winreg.CloseKey(k)


def conv(kind, v):
    if kind in ("dword", "qword"):
        return int(v)
    if kind == "bin":
        return bytes.fromhex(v) if isinstance(v, str) else bytes(v)
    return str(v)


def rwrite(h, p, n, kind, v):
    k = winreg.CreateKeyEx(H[h], p, 0, winreg.KEY_SET_VALUE | WOW)
    try:
        winreg.SetValueEx(k, n, 0, KT[kind], conv(kind, v))
    finally:
        winreg.CloseKey(k)


def rdel(h, p, n):
    try:
        k = winreg.OpenKey(H[h], p, 0, winreg.KEY_SET_VALUE | WOW)
    except OSError:
        return
    try:
        winreg.DeleteValue(k, n)
    except OSError:
        pass
    finally:
        winreg.CloseKey(k)


def subkeys(h, p):
    out = []
    try:
        k = winreg.OpenKey(H[h], p, 0, winreg.KEY_READ | WOW)
    except OSError:
        return out
    try:
        i = 0
        while True:
            try:
                out.append(winreg.EnumKey(k, i))
                i += 1
            except OSError:
                break
    finally:
        winreg.CloseKey(k)
    return out


def same(kind, cur, v):
    try:
        if kind in ("dword", "qword"):
            return int(cur) == int(v)
        if kind == "bin":
            return bytes(cur) == conv("bin", v)
        return str(cur) == str(v)
    except Exception:
        return False


def toint(x):
    if isinstance(x, int):
        return x
    x = str(x).strip()
    try:
        return int(x, 10)
    except ValueError:
        return int(x, 0)


def kv_has(cur, token):
    return token in [x.strip() for x in str(cur or "").split(";") if x.strip()]


def kv_merge(cur, token):
    key = token.split("=")[0] + "="
    parts = [x.strip() for x in str(cur or "").split(";") if x.strip() and not x.strip().startswith(key)]
    parts.append(token)
    return ";".join(parts) + ";"


def bkey(h, p, n):
    return h + "\\" + p + "\\" + n


def enc(v):
    return v.hex() if isinstance(v, (bytes, bytearray)) else v


def reg_on(h, p, n, kind, target, merge=None, touched=None):
    """Write a value, remembering what was there first."""
    cur = rread(h, p, n)
    key = bkey(h, p, n)
    if touched is not None:
        touched.append(key)
    bk = state()["backup"]
    final = kv_merge(cur[0] if cur else "", target) if merge == "kv" else target
    already = cur is not None and (kv_has(cur[0], target) if merge == "kv" else same(kind, cur[0], target))
    if key not in bk and not already:
        bk[key] = {"e": cur is not None, "t": cur[1] if cur else None, "v": enc(cur[0]) if cur else None}
    rwrite(h, p, n, kind, final)


def reg_off(h, p, n, kind, d):
    b = state()["backup"].pop(bkey(h, p, n), None)
    if b is not None:
        if b["e"]:
            v = bytes.fromhex(b["v"]) if b["t"] == winreg.REG_BINARY else b["v"]
            k = winreg.CreateKeyEx(H[h], p, 0, winreg.KEY_SET_VALUE | WOW)
            try:
                winreg.SetValueEx(k, n, 0, b["t"], v)
            finally:
                winreg.CloseKey(k)
        else:
            rdel(h, p, n)
    elif d is not None:
        rwrite(h, p, n, kind, d)
    else:
        rdel(h, p, n)


# ---------------------------------------------------------------- power / boot helpers
PLAN_HIGH = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
PLAN_ULT = "e9a42b02-d5df-448d-aa00-03f14749eb61"
PLAN_BAL = "381b4222-f694-41f0-9685-ff5bb260df2e"
GUID_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")


def active_plan():
    r = run(["powercfg", "/getactivescheme"], 15)
    m = GUID_RE.search(r.stdout or "")
    nm = re.search(r"\(([^)]+)\)", r.stdout or "")
    return (m.group(1).lower(), (nm.group(1) if nm else "")) if m else None


def pc_get(sub, setting):
    """Returns (ac, dc, scheme_guid) or None."""
    r = run(["powercfg", "/query", "SCHEME_CURRENT", sub, setting], 15)
    if r.returncode != 0:
        return None
    hx = re.findall(r"0x[0-9a-fA-F]{8}", r.stdout or "")
    pl = active_plan()
    if len(hx) < 2 or not pl:
        return None
    return int(hx[-2], 16), int(hx[-1], 16), pl[0]


def pc_set(scheme, sub, setting, ac=None, dc=None):
    for flag, v in (("/setacvalueindex", ac), ("/setdcvalueindex", dc)):
        if v is None:
            continue
        r = run(["powercfg", flag, scheme, sub, setting, str(int(v))], 15)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout or "powercfg failed").strip()[:140])
    run(["powercfg", "/setactive", "SCHEME_CURRENT"], 15)


def bcd_enum(i, cache=None):
    if cache is not None and i in cache:
        return cache[i]
    out = None
    try:
        r = run(["bcdedit", "/enum", i], 15)
        if r.returncode == 0:
            out = {}
            for line in (r.stdout or "").splitlines():
                m = re.match(r"^(\S+)\s{2,}(.+?)\s*$", line)
                if m:
                    out[m.group(1).lower()] = m.group(2)
    except Exception:
        out = None
    if cache is not None:
        cache[i] = out
    return out


def bcd_get(i, n, cache=None):
    d = bcd_enum(i, cache)
    return None if d is None else d.get(n.lower())


def bcd_cmd(*a):
    r = run(["bcdedit"] + list(a), 20)
    if r.returncode != 0:
        raise RuntimeError(((r.stderr or r.stdout or "bcdedit failed").strip().splitlines() or ["bcdedit failed"])[-1][:140])


# ---------------------------------------------------------------- catalog
TW = []


def tw(id, page, cat, title, desc, risk, ops, pf=0, restart=False, p=None, det=None):
    TW.append(dict(id=id, page=page, cat=cat, title=title, desc=desc, risk=risk, ops=ops, pf=pf,
                   restart=restart, p=p, det=det))


def R(h, p, n, k, v, d=None, m=None):
    return {"t": "reg", "h": h, "p": p, "n": n, "k": k, "v": v, "d": d, "m": m}


def RS(h, p, n, k, v, d=None):
    return {"t": "regsub", "h": h, "p": p, "n": n, "k": k, "v": v, "d": d}


def PC(sub, g, v, d=None, dc=False):
    return {"t": "pc", "s": sub, "g": g, "v": v, "d": d, "dc": dc}


def BCD(i, n, v, d=None):
    return {"t": "bcd", "i": i, "n": n, "v": v, "d": d}


def FN(name):
    return {"t": "fn", "f": name}


def SVC(n):
    return {"t": "svc", "n": n}


def CMD(on, off):
    return {"t": "cmd", "on": on, "off": off}


def num(mn, mx, df, rec, f="d", u="", st=1, lo=None, hi=None, pre=(), hint="", lab=None, dyn=None):
    return {"k": "num", "min": mn, "max": mx, "df": df, "rec": rec, "f": f, "u": u, "st": st,
            "lo": mn if lo is None else lo, "hi": mx if hi is None else hi,
            "pre": [{"v": a, "l": b, "n": c} for a, b, c in pre], "hint": hint, "lab": lab, "dyn": dyn}


def ch(opts, rec, df=None):
    return {"k": "ch", "df": df, "rec": rec, "o": [{"v": a, "l": b, "n": c} for a, b, c in opts]}


MM = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile"
ADV = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced"
CPD = r"Control Panel\Desktop"
MEMM = r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management"
GCS = r"System\GameConfigStore"
DVR = r"Software\Microsoft\Windows\CurrentVersion\GameDVR"
GBAR = r"Software\Microsoft\GameBar"
POL = r"SOFTWARE\Policies\Microsoft\Windows"
SVCP = r"SYSTEM\CurrentControlSet\Services"
CPM = r"Control Panel\Mouse"
CPK = r"Control Panel\Keyboard"
ACC = r"Control Panel\Accessibility"
TCPIF = r"SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces"
SUB_PROC = "54533251-82be-4824-96c1-47b60b740d00"
SUB_PCIE = "ee12f906-d277-404b-b6da-e5fa1a576df5"
SUB_DISK = "0012ee47-9041-4b5d-9b77-535fba8b1442"
SUB_USB = "2a737441-1930-4402-8d77-b2bebba308a3"

# ---- Gaming
tw("hags", "Gaming", "GPU", "Hardware-accelerated GPU scheduling",
   "Lets the GPU manage its own video memory scheduling. Can cut latency and smooth frame pacing on supported cards. Needs a recent driver.",
   "good", [R("HKLM", r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers", "HwSchMode", "dword", 2)], pf=2, restart=True)
tw("mpo", "Gaming", "GPU", "Turn off Multiplane Overlay (MPO)",
   "Fixes stutter, flicker and black screens on some NVIDIA and AMD setups. Does nothing for many others.",
   "warn", [R("HKLM", r"SOFTWARE\Microsoft\Windows\Dwm", "OverlayTestMode", "dword", 5)], restart=True)
tw("winopt", "Gaming", "Display", "Optimizations for windowed games",
   "Upgrades older DirectX 10/11 windowed and borderless games to the modern flip presentation model for lower latency. Windows 11 22H2 or newer.",
   "good", [R("HKCU", r"Software\Microsoft\DirectX\UserGpuPreferences", "DirectXUserGlobalSettings", "sz",
              "SwapEffectUpgradeEnable=1", m="kv")], pf=2)
tw("fso", "Gaming", "Display", "Turn off fullscreen optimizations",
   "Lets games take direct control of the display. Helps some older titles, but a few newer ones prefer it on.",
   "warn", [R("HKCU", GCS, "GameDVR_FSEBehaviorMode", "dword", 2),
            R("HKCU", GCS, "GameDVR_HonorUserFSEBehaviorMode", "dword", 1),
            R("HKCU", GCS, "GameDVR_DXGIHonorFSEWindowsCompatible", "dword", 1),
            R("HKCU", GCS, "GameDVR_EFSEFeatureFlags", "dword", 0)], pf=2)
tw("gamemode", "Gaming", "Background load", "Turn on Game Mode",
   "Windows pauses background updates and gives your game more CPU time while it runs.",
   "good", [R("HKCU", GBAR, "AutoGameModeEnabled", "dword", 1), R("HKCU", GBAR, "AllowAutoGameMode", "dword", 1)], pf=1)
tw("gamedvr", "Gaming", "Background load", "Turn off background game recording",
   "Stops Windows from quietly capturing gameplay in the background, which costs a little GPU and disk.",
   "good", [R("HKCU", GCS, "GameDVR_Enabled", "dword", 0), R("HKCU", DVR, "AppCaptureEnabled", "dword", 0),
            R("HKCU", DVR, "HistoricalCaptureEnabled", "dword", 0)], pf=1)
tw("gamebar", "Gaming", "Background load", "Turn off Xbox Game Bar",
   "Removes an overlay and its background helpers that start with Windows.",
   "good", [R("HKCU", GBAR, "UseNexusForGameBarEnabled", "dword", 0), R("HKCU", GBAR, "ShowStartupPanel", "dword", 0)], pf=1)
tw("mmcss_prio", "Gaming", "Scheduler", "Game thread priority",
   "How the multimedia scheduler ranks your games against other work. Higher means games win more often.",
   "warn", [R("HKLM", MM + r"\Tasks\Games", "Priority", "dword", "$", d=2)], pf=2,
   p=num(1, 8, 2, 6, pre=[(2, "Windows default", "Normal ranking"), (4, "Medium", "A modest bump"),
                          (6, "High", "Games clearly ahead of background tasks"),
                          (8, "Highest", "Maximum. Background tasks can feel sluggish")],
         hint="Lower = fairer to other apps. Higher = games first."))
tw("mmcss_cat", "Gaming", "Scheduler", "Game scheduling category: High",
   "Puts game threads in the High category of the multimedia scheduler and boosts their disk I/O priority.",
   "good", [R("HKLM", MM + r"\Tasks\Games", "Scheduling Category", "sz", "High", d="Medium"),
            R("HKLM", MM + r"\Tasks\Games", "SFIO Priority", "sz", "High", d="Normal")], pf=2)
tw("hvci", "Gaming", "Security for speed", "Turn off Memory Integrity (HVCI)",
   "Turns off a hypervisor-based security feature that costs a few percent FPS in some games. Lowers protection against kernel malware.",
   "bad", [R("HKLM", r"SYSTEM\CurrentControlSet\Control\DeviceGuard\Scenarios\HypervisorEnforcedCodeIntegrity",
             "Enabled", "dword", 0)], restart=True)
tw("hypervisor", "Gaming", "Security for speed", "Turn off the Windows hypervisor",
   "Stops Hyper-V and virtualization-based security from loading, which can win back FPS. Breaks WSL2, Docker, Windows Sandbox and Android apps until turned back on.",
   "warn", [BCD("{current}", "hypervisorlaunchtype", "off", d="auto")], restart=True)
tw("mitig", "Gaming", "Security for speed", "Turn off Spectre and Meltdown patches",
   "Removes CPU vulnerability mitigations. Faster on some older CPUs, but less secure.",
   "bad", [R("HKLM", MEMM, "FeatureSettingsOverride", "dword", 3), R("HKLM", MEMM, "FeatureSettingsOverrideMask", "dword", 3)],
   restart=True)

# ---- Performance
tw("powerplan", "Performance", "Power", "High performance power plan",
   "Stops your CPU from slowing down to save power. Pick High or Ultimate Performance.", "good", [FN("plan")], pf=1,
   p=ch([("high", "High performance", "Keeps clocks up and cores awake. Works on any PC"),
         ("ultimate", "Ultimate Performance", "Same idea with even less power saving. Not on every PC")], rec="high"))
tw("aspm", "Performance", "Power", "Turn off PCIe link power saving",
   "Keeps the link to your GPU and NVMe drive fully awake, which avoids wake-up hiccups. Applies while plugged in.",
   "good", [PC(SUB_PCIE, "501a4d13-42af-4429-9fd1-a8218c268e20", 0, d=2)], pf=2)
tw("diskidle", "Performance", "Power", "Never spin down disks",
   "Stops Windows from putting drives to sleep while plugged in, so games and apps don't stall waiting for a drive.",
   "good", [PC(SUB_DISK, "6738e2c4-e8a5-4a42-b16a-e040e769756e", 0, d=1200)], pf=1)
tw("anim", "Performance", "Visuals", "Turn off window animations",
   "Minimize, maximize and taskbar animations are skipped, so Windows feels snappier. Sign out and back in to see it.",
   "good", [R("HKCU", r"Control Panel\Desktop\WindowMetrics", "MinAnimate", "sz", "0", d="1"),
            R("HKCU", ADV, "TaskbarAnimations", "dword", 0, d=1)], pf=1)
tw("transp", "Performance", "Visuals", "Turn off transparency effects",
   "Frees up some GPU work, especially on integrated graphics.", "good",
   [R("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "EnableTransparency", "dword", 0, d=1)], pf=2)
tw("bgapps", "Performance", "Background load", "Stop apps running in the background",
   "Store apps can't keep working while you're not using them. Saves RAM and CPU.", "good",
   [R("HKCU", r"Software\Microsoft\Windows\CurrentVersion\BackgroundAccessApplications", "GlobalUserDisabled", "dword", 1),
    R("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Search", "BackgroundAppGlobalToggle", "dword", 0)], pf=1)
tw("widgets", "Performance", "Background load", "Turn off Widgets and News feed",
   "Stops the widgets board and the news feed from loading in the background.", "good",
   [R("HKLM", r"SOFTWARE\Policies\Microsoft\Dsh", "AllowNewsAndInterests", "dword", 0),
    R("HKLM", POL + r"\Windows Feeds", "EnableFeeds", "dword", 0)], pf=2)
tw("startdelay", "Performance", "Startup", "Remove the startup app delay",
   "Windows normally waits a few seconds after sign-in before starting your apps. This starts them right away.", "good",
   [R("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Explorer\Serialize", "StartupDelayInMSec", "dword", 0)], pf=1)
tw("fastboot", "Performance", "Startup", "Turn off fast startup",
   "Makes Shut down a true shutdown. Boots a little slower but clears driver and memory state, which fixes odd stutter and glitches.",
   "good", [R("HKLM", r"SYSTEM\CurrentControlSet\Control\Session Manager\Power", "HiberbootEnabled", "dword", 0, d=1)])
tw("sysmain", "Performance", "Services", "Turn off SysMain (Superfetch)",
   "Stops background app preloading. Good on SSDs, can slow app launches on hard drives.", "warn",
   [R("HKLM", SVCP + r"\SysMain", "Start", "dword", 4, d=2), SVC("SysMain")], pf=3)
tw("wsearch", "Performance", "Services", "Pause Windows Search indexing",
   "Stops the indexer from scanning your drives. Start menu and Explorer searches get slower.", "warn",
   [R("HKLM", SVCP + r"\WSearch", "Start", "dword", 4, d=2), SVC("WSearch")])

# ---- Input latency
tw("mouse_accel", "Input latency", "Mouse", "Turn off mouse acceleration",
   "Same as unticking Enhance pointer precision. Your hand movement maps 1:1 to the cursor.", "good",
   [R("HKCU", CPM, "MouseSpeed", "sz", "0", d="1"), R("HKCU", CPM, "MouseThreshold1", "sz", "0", d="6"),
    R("HKCU", CPM, "MouseThreshold2", "sz", "0", d="10")], pf=1)
tw("mouse_sens", "Input latency", "Mouse", "Pointer speed",
   "The Windows pointer slider, with the real multiplier shown. 10 is 1:1 at 100% display scaling.", "good",
   [R("HKCU", CPM, "MouseSensitivity", "sz", "$", d="10")],
   p=num(1, 20, 10, 10,
         lab=["x0.03", "x0.06", "x0.13", "x0.25", "x0.38", "x0.50", "x0.63", "x0.75", "x0.88", "x1.00",
              "x1.25", "x1.50", "x1.75", "x2.00", "x2.25", "x2.50", "x2.75", "x3.00", "x3.25", "x3.50"],
         pre=[(4, "Slow", "x0.25"), (6, "Low", "x0.50"), (10, "Default", "x1.00, 1:1 movement"),
              (14, "Fast", "x2.00"), (20, "Max", "x3.50")],
         hint="Most players leave this at 10 and change DPI instead."))
tw("kbd_delay", "Input latency", "Keyboard", "Key repeat delay",
   "How long you hold a key before it starts repeating. Shorter feels more responsive.", "good",
   [R("HKCU", CPK, "KeyboardDelay", "sz", "$", d="1")], pf=1,
   p=num(0, 3, 1, 0, lab=["250 ms", "500 ms", "750 ms", "1000 ms"],
         pre=[(0, "Shortest", "250 ms"), (1, "Default", "500 ms"), (2, "Long", "750 ms"), (3, "Longest", "1 second")]))
tw("mouse_queue", "Input latency", "Mouse", "Mouse input queue size",
   "How many mouse events Windows buffers. Smaller can trim buffering, but a queue that's too small drops moves from high-polling mice.",
   "warn", [R("HKLM", SVCP + r"\mouclass\Parameters", "MouseDataQueueSize", "dword", "$", d=100)], restart=True, pf=3,
   p=num(8, 1024, 100, 50, f="x", st=2,
         pre=[(20, "Tight", "Smallest sensible buffer. 1000 Hz mice only"), (50, "Smaller", "Light trim"),
              (100, "Windows default", "0x64"), (200, "Roomy", "Safer with 4000 to 8000 Hz mice"), (400, "Large", "Rarely useful")],
         hint="There's no clear benchmark win either way. Test what feels best."))
tw("kbd_queue", "Input latency", "Keyboard", "Keyboard input queue size",
   "How many key events Windows buffers. Same trade-off as the mouse queue.",
   "warn", [R("HKLM", SVCP + r"\kbdclass\Parameters", "KeyboardDataQueueSize", "dword", "$", d=100)], restart=True, pf=3,
   p=num(8, 1024, 100, 50, f="x", st=2,
         pre=[(20, "Tight", "Smallest sensible buffer"), (50, "Smaller", "Light trim"), (100, "Windows default", "0x64"),
              (200, "Roomy", "Safer with fast-polling boards")],
         hint="Keep it generous if you ever see missed keystrokes."))
tw("sticky", "Input latency", "Keyboard", "Turn off Sticky, Filter and Toggle Keys popups",
   "Stops the shortcut prompts that can steal focus from a game when you tap Shift or hold a key.", "good",
   [R("HKCU", ACC + r"\StickyKeys", "Flags", "sz", "506", d="510"), R("HKCU", ACC + r"\Keyboard Response", "Flags", "sz", "122", d="126"),
    R("HKCU", ACC + r"\ToggleKeys", "Flags", "sz", "58", d="62")], pf=1)
tw("usb_suspend", "Input latency", "USB", "Turn off USB selective suspend",
   "Stops Windows from sleeping your USB mouse and keyboard to save power. Applies while plugged in.", "good",
   [PC(SUB_USB, "48e6b7a6-50f5-4782-a5d4-53bb8f07e226", 0, d=1)], pf=2)
tw("hid_awake", "Input latency", "USB", "Keep USB and Bluetooth devices awake",
   "Turns off 'allow the computer to turn off this device' on every USB device Windows lets us edit.", "warn",
   [FN("usb_epm")], pf=3, restart=True)
tw("csrss", "Input latency", "Priority", "Raise the input handler priority",
   "Gives csrss.exe, which relays your mouse and keyboard input, more CPU priority. The benefit is debated.",
   "warn", [R("HKLM", r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\csrss.exe\PerfOptions",
              "CpuPriorityClass", "dword", "$")], restart=True,
   p=ch([(6, "Above normal", "Gentle. Input threads go first without starving other work"),
         (3, "High", "Strongest. Can starve background tasks under heavy load")], rec=6))
tw("timerres", "Input latency", "Timer", "Honor global timer resolution requests",
   "Windows 11 stopped letting one game's 0.5 ms timer request speed up the whole system. This brings the old behavior back for steadier frame pacing.",
   "warn", [R("HKLM", r"SYSTEM\CurrentControlSet\Control\Session Manager\kernel", "GlobalTimerResolutionRequests", "dword", 1)],
   restart=True, pf=3)

# ---- CPU and Boot
tw("numproc", "CPU and Boot", "Cores", "Limit logical processors",
   "Caps how many threads Windows boots with. A few older games run smoother on fewer, but modern games want all of them. Pick what suits your CPU.",
   "warn", [BCD("{current}", "numproc", "$")], restart=True,
   p=num(1, 256, 0, 0, dyn="cpu", hint="Physical cores only roughly mimics turning Hyper-Threading off."))
tw("coreparking", "CPU and Boot", "Cores", "Core parking",
   "Windows puts idle cores to sleep and wakes them slowly. Raise the minimum so cores stay ready. Applies while plugged in.",
   "good", [PC(SUB_PROC, "0cc5b647-c1df-4637-891a-dec35c318583", "$", d=50)], pf=2,
   p=num(0, 100, 50, 100, u="%", st=5,
         pre=[(0, "Park freely", "Most power saving"), (50, "Typical balanced", "What many plans use"), (100, "No parking", "Every core ready")]))
tw("pmin", "CPU and Boot", "Cores", "Minimum processor state",
   "The lowest speed your CPU is allowed to idle at. Raising it keeps clocks high so there's no ramp-up delay. Runs hotter. Applies while plugged in.",
   "warn", [PC(SUB_PROC, "893dee8e-2bef-41e0-89c6-b55d0929964c", "$", d=5)], pf=3,
   p=num(5, 100, 5, 100, u="%", st=5,
         pre=[(5, "Windows default", "Idles freely"), (50, "Half", "Quicker ramp, modest heat"),
              (100, "Locked high", "No ramp-up at all. Hotter and louder")]))
tw("boost", "CPU and Boot", "Cores", "Aggressive CPU boost",
   "Lets the CPU jump to its top boost clock sooner. Applies while plugged in.", "good",
   [PC(SUB_PROC, "be337238-0d82-4146-a960-4f3749d470c7", 2, d=3)], pf=2)
tw("cpuidle", "CPU and Boot", "Cores", "Turn off CPU idle states",
   "Lowest input delay, but a lot more heat and power use. Not for laptops.", "bad",
   [PC(SUB_PROC, "5d76a2ca-e8c0-402f-a133-2158492d58ad", 1, d=0)])
tw("powerthrottle", "CPU and Boot", "Cores", "Turn off power throttling",
   "Stops Windows from slowing apps it thinks are in the background.", "good",
   [R("HKLM", r"SYSTEM\CurrentControlSet\Control\Power\PowerThrottling", "PowerThrottlingOff", "dword", 1)], pf=2)
tw("dyntick", "CPU and Boot", "Timer", "Turn off dynamic tick",
   "Keeps the system timer ticking steadily instead of pausing when idle. Steadier timing, slightly more power.", "warn",
   [BCD("{current}", "disabledynamictick", "yes")], restart=True, pf=3)
tw("hpet", "CPU and Boot", "Timer", "Don't force the platform clock (HPET)",
   "Stops Windows from using the slower HPET timer when your CPU has a better one.", "good",
   [BCD("{current}", "useplatformclock", "false")], restart=True, pf=2)
tw("bootwait", "CPU and Boot", "Boot", "Boot menu timeout",
   "How long the boot menu waits when you have more than one Windows install. Only matters with a boot menu.", "good",
   [BCD("{bootmgr}", "timeout", "$", d=30)],
   p=num(0, 30, 30, 3, u="s", pre=[(0, "Instant", "No wait"), (3, "3 seconds", "Quick"), (10, "10 seconds", ""), (30, "Windows default", "30 seconds")]))
tw("hibernate", "CPU and Boot", "Boot", "Turn off hibernation",
   "Frees disk space equal to your RAM. Also turns off fast startup and hibernate.", "warn",
   [CMD([["powercfg", "/h", "off"]], [["powercfg", "/h", "on"]])],
   det={"h": "HKLM", "p": r"SYSTEM\CurrentControlSet\Control\Power", "n": "HibernateEnabled", "v": 0})
tw("memcomp", "CPU and Boot", "Memory", "Turn off memory compression",
   "Skips compressing RAM. Saves some CPU, but needs plenty of free RAM.", "warn", [FN("memcomp")], restart=True, pf=3)

# ---- Registry
tw("prio_sep", "Registry", "Scheduler", "CPU time-slice behavior",
   "Win32PrioritySeparation. Controls how long a thread runs before Windows switches, and how much the foreground app is favored.",
   "warn", [R("HKLM", r"SYSTEM\CurrentControlSet\Control\PriorityControl", "Win32PrioritySeparation", "dword", "$", d=2)], pf=3,
   p=dict(num(0, 63, 2, 0x28, f="x",
              pre=[(0x02, "Windows default", "Short, variable, 3:1 on desktop Windows"),
                   (0x26, "0x26", "Same behavior as the default, spelled out"),
                   (0x28, "Short, fixed", "Equal short slices, no foreground bias"),
                   (0x24, "Short, variable, no boost", "Switches fast, no foreground favoring"),
                   (0x18, "Server style", "Long, fixed. Best throughput, worst responsiveness")],
              hint="Changes are subtle and depend on what else is running. Benchmark your own games."),
          k="bits", g=[
       {"n": "Foreground boost", "lo": 0, "o": [[0, "None", "1:1"], [1, "Medium", "2:1"], [2, "High", "3:1"]]},
       {"n": "Quantum type", "lo": 2, "o": [[0, "Default", "Variable on desktop"], [1, "Variable", "Foreground runs longer"], [2, "Fixed", "Equal for all"]]},
       {"n": "Quantum length", "lo": 4, "o": [[0, "Default", "Short on desktop"], [1, "Long", "Fewer switches"], [2, "Short", "Snappier switching"]]}]))
tw("sysresp", "Registry", "Scheduler", "Multimedia CPU reserve",
   "SystemResponsiveness. The share of CPU held back for background tasks so audio and video don't stutter. Lower gives games more.",
   "good", [R("HKLM", MM, "SystemResponsiveness", "dword", "$", d=20)], pf=2,
   p=num(0, 100, 20, 10, u="%", pre=[(20, "Windows default", "20% held back"), (10, "Common", "Half the reserve"), (0, "Minimum", "Games get everything")]))
tw("netthrottle", "Registry", "Network", "Network throttling",
   "NetworkThrottlingIndex. Windows limits network packets while multimedia is playing. The maximum value turns that off.",
   "warn", [R("HKLM", MM, "NetworkThrottlingIndex", "dword", "$", d=10)], pf=2,
   p=num(0, 0xFFFFFFFF, 10, 0xFFFFFFFF, f="x", lo=1, hi=100,
         pre=[(10, "Windows default", "10 packets per ms"), (30, "Relaxed", "Looser limit"), (70, "Loose", "Almost no limit"),
              (0xFFFFFFFF, "Off", "No throttling")],
         hint="Off is the usual choice for gaming and calls."))
tw("hung", "Registry", "Timeouts", "Hung app timeout",
   "How long Windows waits before calling an app unresponsive.", "good",
   [R("HKCU", CPD, "HungAppTimeout", "sz", "$", d="5000")], pf=2,
   p=num(1000, 20000, 5000, 3000, u="ms", st=500, pre=[(2000, "Quick", "2 seconds"), (3000, "Snappy", "3 seconds"), (5000, "Windows default", "5 seconds")]))
tw("killapp", "Registry", "Timeouts", "App close timeout",
   "How long Windows waits for an app to close during shutdown before ending it.", "good",
   [R("HKCU", CPD, "WaitToKillAppTimeout", "sz", "$", d="20000")], pf=2,
   p=num(1000, 20000, 20000, 5000, u="ms", st=500, pre=[(2000, "Fast", "2 seconds"), (5000, "Quick", "5 seconds"), (20000, "Windows default", "20 seconds")]))
tw("killsvc", "Registry", "Timeouts", "Service close timeout",
   "How long Windows waits for services to stop at shutdown.", "good",
   [R("HKLM", r"SYSTEM\CurrentControlSet\Control", "WaitToKillServiceTimeout", "sz", "$", d="5000")], pf=2,
   p=num(1000, 20000, 5000, 2000, u="ms", st=500, pre=[(2000, "Fast", "2 seconds"), (5000, "Windows default", "5 seconds")]))
tw("autoend", "Registry", "Timeouts", "End unresponsive tasks automatically",
   "Closes stuck apps at shutdown without asking you first.", "good", [R("HKCU", CPD, "AutoEndTasks", "sz", "1", d="0")], pf=2)
tw("menudelay", "Registry", "Responsiveness", "Menu open delay",
   "How long you hover before a submenu opens.", "good", [R("HKCU", CPD, "MenuShowDelay", "sz", "$", d="400")], pf=1,
   p=num(0, 1000, 400, 50, u="ms", st=10, pre=[(0, "Instant", "Can feel twitchy"), (50, "Snappy", ""), (200, "Relaxed", ""), (400, "Windows default", "")]))
tw("hover", "Registry", "Responsiveness", "Hover preview delay",
   "How long you hover before tooltips and previews appear.", "good", [R("HKCU", CPM, "MouseHoverTime", "sz", "$", d="400")],
   p=num(10, 400, 400, 100, u="ms", st=10, pre=[(10, "Instant", "Tooltips may pop up by accident"), (100, "Snappy", ""), (400, "Windows default", "")]))
tw("tbhover", "Registry", "Responsiveness", "Taskbar preview delay",
   "How long you hover on a taskbar icon before its preview opens.", "good",
   [R("HKCU", ADV, "ExtendedUIHoverTime", "dword", "$", d=400)],
   p=num(1, 400, 400, 50, u="ms", st=10, pre=[(1, "Instant", ""), (50, "Snappy", ""), (400, "Windows default", "")]))
tw("kernelram", "Registry", "Memory", "Keep the kernel in RAM",
   "DisablePagingExecutive. Stops drivers and the kernel from being paged to disk. Needs plenty of RAM.", "warn",
   [R("HKLM", MEMM, "DisablePagingExecutive", "dword", 1, d=0)], restart=True, pf=3)
tw("lockscreen", "Registry", "Shell", "Turn off the lock screen",
   "Skips the lock screen picture and goes straight to sign in.", "good",
   [R("HKLM", POL + r"\Personalization", "NoLockScreen", "dword", 1)])
tw("cortana", "Registry", "Shell", "Turn off Cortana",
   "For Windows 10. Cortana is already gone from recent Windows 11.", "good",
   [R("HKLM", POL + r"\Windows Search", "AllowCortana", "dword", 0)])
tw("aeroshake", "Registry", "Shell", "Turn off Aero Shake",
   "Shaking a window no longer minimizes everything else.", "good", [R("HKCU", ADV, "DisallowShaking", "dword", 1)])
tw("fileext", "Registry", "Shell", "Show file extensions",
   "Shows .exe, .png and so on in Explorer, which helps spot fake files.", "good", [R("HKCU", ADV, "HideFileExt", "dword", 0, d=1)])
tw("werr", "Registry", "Services", "Turn off Windows Error Reporting",
   "Stops crash reports from being collected and sent.", "warn",
   [R("HKLM", r"SOFTWARE\Microsoft\Windows\Windows Error Reporting", "Disabled", "dword", 1)], pf=3)
tw("defender", "Registry", "Security for speed", "Turn off Windows Defender",
   "Sets the policy that disables antivirus. Tamper Protection usually reverts it, so turn that off in Windows Security first. Not recommended.",
   "bad", [R("HKLM", r"SOFTWARE\Policies\Microsoft\Windows Defender", "DisableAntiSpyware", "dword", 1)], restart=True)

# ---- Privacy
tw("telemetry", "Privacy", "Telemetry", "Stop sending diagnostic data",
   "Sets telemetry to the minimum your edition allows and stops the DiagTrack service.", "good",
   [R("HKLM", POL + r"\DataCollection", "AllowTelemetry", "dword", 0), R("HKLM", SVCP + r"\DiagTrack", "Start", "dword", 4, d=2),
    SVC("DiagTrack")], pf=2)
tw("adid", "Privacy", "Ads", "Turn off advertising ID", "Apps can't use your ad profile.", "good",
   [R("HKCU", r"Software\Microsoft\Windows\CurrentVersion\AdvertisingInfo", "Enabled", "dword", 0, d=1)], pf=1)
tw("tips", "Privacy", "Ads", "Turn off tips, suggestions and ads in Windows",
   "Removes Start menu suggestions, lock screen tips and silent app installs.", "good",
   [R("HKCU", r"Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager", n, "dword", 0, d=1)
    for n in ("SubscribedContent-338388Enabled", "SubscribedContent-338389Enabled", "SystemPaneSuggestionsEnabled",
              "SoftLandingEnabled", "SilentInstalledAppsEnabled", "ContentDeliveryAllowed")], pf=1)
tw("activity", "Privacy", "Tracking", "Turn off activity history", "Stops tracking the apps and files you open.", "good",
   [R("HKLM", POL + r"\System", "EnableActivityFeed", "dword", 0), R("HKLM", POL + r"\System", "PublishUserActivities", "dword", 0),
    R("HKLM", POL + r"\System", "UploadUserActivities", "dword", 0)], pf=2)
tw("location", "Privacy", "Tracking", "Turn off location tracking", "Apps can't read your location.", "good",
   [R("HKLM", POL + r"\LocationAndSensors", "DisableLocation", "dword", 1)])
tw("bing", "Privacy", "Search", "Turn off Bing in Start search", "Search stays on your PC.", "good",
   [R("HKCU", r"Software\Policies\Microsoft\Windows\Explorer", "DisableSearchBoxSuggestions", "dword", 1)], pf=1)
tw("feedback", "Privacy", "Tracking", "Stop feedback prompts", "Windows stops asking you to rate things.", "good",
   [R("HKCU", r"Software\Microsoft\Siuf\Rules", "NumberOfSIUFInPeriod", "dword", 0)], pf=1)

# ---- Network
tw("nagle", "Network", "Latency", "Turn off Nagle's algorithm",
   "Sends small packets immediately instead of bundling them. Lowers latency in online games. Applied to every network adapter.",
   "warn", [RS("HKLM", TCPIF, "TcpAckFrequency", "dword", 1), RS("HKLM", TCPIF, "TCPNoDelay", "dword", 1)], pf=2, restart=True)
tw("dns", "Network", "DNS", "Use a faster DNS server",
   "Often quicker than your ISP's DNS. Your old DNS settings are saved so you can switch back.", "good", [FN("dns")],
   p=ch([("cloudflare", "Cloudflare", "1.1.1.1 and 1.0.0.1. Fast and privacy focused"), ("google", "Google", "8.8.8.8 and 8.8.4.4"),
         ("quad9", "Quad9", "9.9.9.9 and 149.112.112.112. Blocks known bad domains"),
         ("opendns", "OpenDNS", "208.67.222.222 and 208.67.220.220")], rec="cloudflare"))
tw("dodl", "Network", "Bandwidth", "Turn off Windows Update delivery sharing",
   "Stops uploading updates to other PCs.", "good",
   [R("HKLM", POL + r"\DeliveryOptimization", "DODownloadMode", "dword", 0)], pf=2)

TBY = {t["id"]: t for t in TW}


def public_catalog():
    out = []
    for t in TW:
        main = next((o for o in t["ops"] if o["t"] in ("reg", "regsub")), None)
        out.append({"id": t["id"], "page": t["page"], "cat": t["cat"], "title": t["title"], "desc": t["desc"],
                    "risk": t["risk"], "pf": t["pf"], "restart": t["restart"], "p": t["p"],
                    "path": (main["h"] + "\\" + main["p"]) if main else "", "name": main["n"] if main else ""})
    return out


# ---------------------------------------------------------------- function ops
DNS_SETS = {"cloudflare": ("1.1.1.1", "1.0.0.1"), "google": ("8.8.8.8", "8.8.4.4"),
            "quad9": ("9.9.9.9", "149.112.112.112"), "opendns": ("208.67.222.222", "208.67.220.220")}


def fn_plan_on(val, touched):
    bk = state()["backup"]
    cur = active_plan()
    if "pp" not in bk and cur and cur[0] != PLAN_HIGH and "ultimate" not in cur[1].lower():
        bk["pp"] = cur[0]
    guid = None
    if val == "ultimate":
        lst = run(["powercfg", "/list"], 15).stdout or ""
        for line in lst.splitlines():
            if "ultimate" in line.lower():
                m = GUID_RE.search(line)
                if m:
                    guid = m.group(1)
                    break
        if not guid:
            r = run(["powercfg", "-duplicatescheme", PLAN_ULT], 15)
            m = GUID_RE.search(r.stdout or "")
            if r.returncode != 0 or not m:
                raise RuntimeError("Ultimate Performance isn't available on this PC. Try High performance.")
            guid = m.group(1)
    else:
        guid = PLAN_HIGH
    r = run(["powercfg", "/setactive", guid], 15)
    if r.returncode != 0 and val != "ultimate":
        d = run(["powercfg", "-duplicatescheme", PLAN_HIGH], 15)
        m = GUID_RE.search(d.stdout or "")
        if m:
            guid = m.group(1)
            r = run(["powercfg", "/setactive", guid], 15)
    if r.returncode != 0:
        raise RuntimeError("Windows wouldn't switch power plans on this PC")
    bk["pp_set"] = {"guid": guid.lower(), "val": val}


def fn_plan_off():
    state()["backup"].pop("pp_set", None)
    g = state()["backup"].pop("pp", None) or PLAN_BAL
    run(["powercfg", "/setactive", g], 15)


def fn_plan_det():
    cur = active_plan()
    if not cur:
        return None
    mine = state()["backup"].get("pp_set")
    if mine and cur[0] == mine["guid"]:
        return {"on": True, "val": mine["val"]}
    if cur[0] == PLAN_HIGH:
        return {"on": True, "val": "high"}
    if "ultimate" in cur[1].lower():
        return {"on": True, "val": "ultimate"}
    return {"on": False, "val": None}


def fn_dns_on(val, touched):
    srv = DNS_SETS.get(val)
    if not srv:
        raise RuntimeError("Unknown DNS provider")
    script = ("$ErrorActionPreference='Stop';$o=@{};"
              "Get-NetAdapter | Where-Object {$_.Status -eq 'Up'} | ForEach-Object {"
              "$i=$_.ifIndex;$o[[string]$i]=@((Get-DnsClientServerAddress -InterfaceIndex $i -AddressFamily IPv4).ServerAddresses);"
              "Set-DnsClientServerAddress -InterfaceIndex $i -ServerAddresses (%s,%s)};"
              "$o | ConvertTo-Json -Compress" % (q(srv[0]), q(srv[1])))
    r = ps(script, 40)
    if r.returncode != 0:
        raise RuntimeError("Couldn't change DNS: " + ((r.stderr or "").strip().splitlines() or ["error"])[0][:120])
    bk = state()["backup"]
    if "dns" not in bk:
        try:
            d = json.loads(r.stdout.strip() or "{}")
            bk["dns"] = {k: ([v] if isinstance(v, str) else list(v or [])) for k, v in d.items()}
        except Exception:
            bk["dns"] = {}
    run(["ipconfig", "/flushdns"], 15)


def fn_dns_off():
    old = state()["backup"].pop("dns", None)
    if old:
        parts = []
        for idx, servers in old.items():
            if servers:
                parts.append("Set-DnsClientServerAddress -InterfaceIndex %d -ServerAddresses (%s)" %
                             (int(idx), ",".join(q(s) for s in servers)))
            else:
                parts.append("Set-DnsClientServerAddress -InterfaceIndex %d -ResetServerAddresses" % int(idx))
        script = "$ErrorActionPreference='Stop';" + ";".join(parts)
    else:
        script = ("$ErrorActionPreference='Stop';Get-NetAdapter | Where-Object {$_.Status -eq 'Up'} | "
                  "ForEach-Object {Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ResetServerAddresses}")
    r = ps(script, 40)
    if r.returncode != 0:
        raise RuntimeError("Couldn't restore DNS")
    run(["ipconfig", "/flushdns"], 15)


USB_BASE = r"SYSTEM\CurrentControlSet\Enum\USB"
EPM = "EnhancedPowerManagementEnabled"


def fn_epm_on(val, touched):
    done = locked = 0
    for vid in subkeys("HKLM", USB_BASE):
        for inst in subkeys("HKLM", USB_BASE + "\\" + vid):
            p = USB_BASE + "\\" + vid + "\\" + inst + "\\Device Parameters"
            cur = rread("HKLM", p, EPM)
            if cur is None or int(cur[0]) == 0:
                continue
            try:
                reg_on("HKLM", p, EPM, "dword", 0, touched=touched)
                done += 1
            except OSError:
                locked += 1
    if done == 0 and locked:
        raise RuntimeError("Windows locked those device keys. Use Device Manager, Power Management tab, instead")
    if done == 0:
        raise RuntimeError("No USB devices with a power setting were found")


def fn_epm_off():
    bk = state()["backup"]
    pre = bkey("HKLM", USB_BASE, "")
    for key in [k for k in bk if k.startswith(pre) and k.endswith("\\" + EPM)]:
        h, p = key.split("\\", 1)
        p, n = p.rsplit("\\", 1)
        try:
            reg_off(h, p, n, "dword", None)
        except OSError:
            pass


def fn_memcomp_on(val, touched):
    r = ps("Disable-MMAgent -MemoryCompression", 40)
    if r.returncode != 0:
        raise RuntimeError("Couldn't change memory compression")


def fn_memcomp_off():
    r = ps("Enable-MMAgent -MemoryCompression", 40)
    if r.returncode != 0:
        raise RuntimeError("Couldn't change memory compression")


FN_ON = {"plan": fn_plan_on, "dns": fn_dns_on, "usb_epm": fn_epm_on, "memcomp": fn_memcomp_on}
FN_OFF = {"plan": fn_plan_off, "dns": fn_dns_off, "usb_epm": fn_epm_off, "memcomp": fn_memcomp_off}
FN_DET = {"plan": fn_plan_det}


# ---------------------------------------------------------------- applying ops
def target(op, val):
    v = op["v"]
    if v == "$":
        v = val
    if op["t"] in ("reg", "regsub") and op["k"] == "sz" and not isinstance(v, str):
        v = str(int(v))
    return v


def do_on(op, val, touched):
    t = op["t"]
    if t == "reg":
        v = target(op, val)
        reg_on(op["h"], op["p"], op["n"], op["k"], v, merge=op.get("m"), touched=touched)
    elif t == "regsub":
        for sub in subkeys(op["h"], op["p"]):
            reg_on(op["h"], op["p"] + "\\" + sub, op["n"], op["k"], target(op, val), touched=touched)
    elif t == "pc":
        v = int(target(op, val))
        key = "pc:%s:%s" % (op["s"], op["g"])
        bk = state()["backup"]
        if key not in bk:
            cur = pc_get(op["s"], op["g"])
            if cur and cur[0] != v:
                bk[key] = {"ac": cur[0], "dc": cur[1], "sch": cur[2]}
        pc_set("SCHEME_CURRENT", op["s"], op["g"], ac=v, dc=v if op["dc"] else None)
    elif t == "bcd":
        v = str(target(op, val))
        key = "bcd:%s:%s" % (op["i"], op["n"])
        bk = state()["backup"]
        if key not in bk:
            prev = bcd_get(op["i"], op["n"])
            if prev is None or prev.lower() != v.lower():
                bk[key] = {"e": prev is not None, "v": prev}
        bcd_cmd("/set", op["i"], op["n"], v)
    elif t == "cmd":
        for c in op["on"]:
            r = run(c, 60)
            if r.returncode != 0:
                raise RuntimeError(((r.stderr or r.stdout or "command failed").strip().splitlines() or ["command failed"])[0][:140])
    elif t == "svc":
        run(["sc", "stop", op["n"]], 30)
    elif t == "fn":
        FN_ON[op["f"]](val, touched)


def do_off(op):
    t = op["t"]
    if t == "reg":
        reg_off(op["h"], op["p"], op["n"], op["k"], op["d"])
    elif t == "regsub":
        for sub in subkeys(op["h"], op["p"]):
            reg_off(op["h"], op["p"] + "\\" + sub, op["n"], op["k"], op["d"])
    elif t == "pc":
        key = "pc:%s:%s" % (op["s"], op["g"])
        b = state()["backup"].pop(key, None)
        ac = b["ac"] if b else op["d"]
        dc = (b["dc"] if b else op["d"]) if op["dc"] else None
        if ac is None:
            return
        try:
            pc_set(b["sch"] if b else "SCHEME_CURRENT", op["s"], op["g"], ac=ac, dc=dc)
        except RuntimeError:
            pc_set("SCHEME_CURRENT", op["s"], op["g"], ac=ac, dc=dc)
    elif t == "bcd":
        key = "bcd:%s:%s" % (op["i"], op["n"])
        b = state()["backup"].pop(key, None)
        if b and b["e"]:
            bcd_cmd("/set", op["i"], op["n"], b["v"])
        elif b is None and op["d"] is not None:
            bcd_cmd("/set", op["i"], op["n"], str(op["d"]))
        else:
            bcd_cmd("/deletevalue", op["i"], op["n"])
    elif t == "cmd":
        for c in op["off"]:
            run(c, 60)
    elif t == "svc":
        run(["sc", "start", op["n"]], 30)
    elif t == "fn":
        FN_OFF[op["f"]]()


# ---------------------------------------------------------------- detecting current state
def op_match(op, cache):
    """True/False, or None when this op can't be read back."""
    t = op["t"]
    try:
        if t == "reg":
            cur = rread(op["h"], op["p"], op["n"])
            if cur is None:
                return False
            if op.get("m") == "kv":
                return kv_has(cur[0], op["v"])
            return same(op["k"], cur[0], op["v"])
        if t == "regsub":
            for sub in subkeys(op["h"], op["p"]):
                cur = rread(op["h"], op["p"] + "\\" + sub, op["n"])
                if cur is not None and same(op["k"], cur[0], op["v"]):
                    return True
            return False
        if t == "pc":
            cur = pc_get(op["s"], op["g"])
            return None if cur is None else cur[0] == int(op["v"])
        if t == "bcd":
            cur = bcd_get(op["i"], op["n"], cache)
            if cache.get(op["i"]) is None:
                return None
            want = str(op["v"]).lower()
            alias = {"false": "no", "true": "yes", "off": "off", "on": "on"}.get(want, want)
            return cur is not None and cur.lower() in (want, alias)
    except Exception:
        return None
    return None


def op_current(op, cache):
    t = op["t"]
    if t == "reg":
        cur = rread(op["h"], op["p"], op["n"])
        return None if cur is None else cur[0]
    if t == "pc":
        cur = pc_get(op["s"], op["g"])
        return None if cur is None else cur[0]
    if t == "bcd":
        return bcd_get(op["i"], op["n"], cache)
    return None


def detect(t, cache=None):
    if cache is None:
        cache = {}
    ops = t["ops"]
    if t.get("det"):
        d = t["det"]
        cur = rread(d["h"], d["p"], d["n"])
        return {"on": cur is not None and same("dword", cur[0], d["v"]), "val": None}
    fns = [o for o in ops if o["t"] == "fn"]
    if fns and fns[0]["f"] in FN_DET:
        return FN_DET[fns[0]["f"]]()
    p = t.get("p")
    main = next((o for o in ops if o.get("v") == "$"), None)
    if main is not None:
        cur = op_current(main, cache)
        if cur is None:
            return {"on": False, "val": None}
        if p["k"] in ("num", "bits"):
            try:
                val = toint(cur)
            except ValueError:
                return {"on": False, "val": None}
            on = val != p["df"]
            if p.get("dyn") == "cpu":
                on = True
            return {"on": on, "val": val}
        return {"on": True, "val": cur}
    res = [op_match(o, cache) for o in ops if o["t"] in ("reg", "regsub", "pc", "bcd")]
    res = [r for r in res if r is not None]
    if not res:
        return None
    return {"on": all(res), "val": None}


def finish_state(t, cache=None):
    st = detect(t, cache)
    if st is not None:
        st["src"] = "windows"
        return st
    ap = state()["applied"].get(t["id"])
    if ap:
        return {"on": True, "val": ap.get("val"), "src": "saved"}
    return {"on": False, "val": None, "src": "saved"}


# ---------------------------------------------------------------- startup apps
RUNKEYS = [("u", "HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run", "Run"),
           ("m", "HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run", "Run"),
           ("w", "HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run", "Run32")]
APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved"
IMPACT = [("discord", "High"), ("steam", "High"), ("teams", "High"), ("epic", "High"), ("battle.net", "High"),
          ("origin", "High"), ("ubisoft", "High"), ("creative cloud", "High"), ("spotify", "Medium"), ("onedrive", "Medium"),
          ("skype", "Medium"), ("dropbox", "Medium"), ("googledrive", "Medium"), ("edge", "Medium"), ("adobe", "Medium"),
          ("zoom", "Medium"), ("nvidia", "Low"), ("realtek", "Low"), ("securityhealth", "Low"), ("ctfmon", "Low")]


def app_impact(name, cmd):
    s = (name + " " + cmd).lower()
    for k, v in IMPACT:
        if k in s:
            return v
    return "Unknown"


def app_enabled(h, sub, name):
    cur = rread(h, APPROVED + "\\" + sub, name)
    if cur is None or not isinstance(cur[0], (bytes, bytearray)) or not cur[0]:
        return True
    return (cur[0][0] & 1) == 0


def list_apps_impl():
    out = []
    for scope, h, path, sub in RUNKEYS:
        try:
            k = winreg.OpenKey(H[h], path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
        except OSError:
            continue
        try:
            i = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(k, i)
                    i += 1
                except OSError:
                    break
                out.append({"id": scope + "|" + name, "name": name, "cmd": str(val), "on": app_enabled(h, sub, name),
                            "impact": app_impact(name, str(val)), "scope": {"u": "You", "m": "All users", "w": "All users (32-bit)"}[scope]})
        finally:
            winreg.CloseKey(k)
    return out


def set_app_impl(aid, enabled):
    scope, name = aid.split("|", 1)
    for s, h, path, sub in RUNKEYS:
        if s == scope:
            if enabled:
                data = b"\x02" + b"\x00" * 11
            else:
                ft = int((time.time() + 11644473600) * 10000000)
                data = b"\x03\x00\x00\x00" + ft.to_bytes(8, "little")
            rwrite(h, APPROVED + "\\" + sub, name, "bin", data)
            return
    raise RuntimeError("Unknown startup entry")


# ---------------------------------------------------------------- temp cleaner
def temp_defs():
    e = os.environ
    la = e.get("LOCALAPPDATA", "")
    sr = e.get("SystemRoot", r"C:\Windows")
    j = os.path.join

    def L(*parts):
        return j(*parts) if parts[0] else ""
    chromium = []
    for b in (r"Google\Chrome", r"Microsoft\Edge", r"BraveSoftware\Brave-Browser"):
        for sub in ("Cache", "Code Cache", "GPUCache"):
            chromium.append(L(la, b, "User Data", "*", sub))
    chromium.append(L(la, r"Mozilla\Firefox\Profiles", "*", "cache2"))
    return [
        {"name": "Windows temp files", "desc": "C:\\Windows\\Temp. Files in use are skipped.", "sel": True, "t": [j(sr, "Temp")]},
        {"name": "User temp files", "desc": "Your %TEMP% folder.", "sel": True,
         "t": [e.get("TEMP", "")] if re.search(r"te?mp", e.get("TEMP", ""), re.I) else []},
        {"name": "Browser cache", "desc": "Chrome, Edge, Brave and Firefox. Sites reload their images once.", "sel": True, "t": chromium},
        {"name": "Windows Update leftovers", "desc": "Downloaded update files that are already installed.", "sel": True,
         "t": [j(sr, "SoftwareDistribution", "Download")]},
        {"name": "Thumbnail cache", "desc": "Explorer previews. Rebuilt as you browse.", "sel": True,
         "t": [L(la, r"Microsoft\Windows\Explorer", "thumbcache_*.db")]},
        {"name": "Crash dumps", "desc": "Memory.dmp and minidumps.", "sel": True,
         "t": [j(sr, "Minidump"), j(sr, "MEMORY.DMP"), L(la, "CrashDumps")]},
        {"name": "Recycle Bin", "desc": "All drives.", "sel": True, "t": ["@recycle"]},
        {"name": "Shader cache", "desc": "DirectX, NVIDIA and AMD caches. Games rebuild them, so expect a little stutter the first time.",
         "sel": False, "t": [L(la, "D3DSCache"), L(la, r"NVIDIA\DXCache"), L(la, r"NVIDIA\GLCache"), L(la, r"AMD\DxCache"), L(la, r"AMD\GLCache")]},
    ]


def is_reparse(entry):
    try:
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & 0x400)
    except Exception:
        return entry.is_symlink()


def walk_size(path):
    total = 0
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for en in it:
                    try:
                        if is_reparse(en):
                            continue
                        if en.is_dir(follow_symlinks=False):
                            stack.append(en.path)
                        else:
                            total += en.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def purge_dir(path):
    """Delete everything inside path, skipping anything in use. Returns bytes freed."""
    freed = 0
    try:
        entries = list(os.scandir(path))
    except OSError:
        return 0
    for en in entries:
        try:
            if is_reparse(en):
                try:
                    os.unlink(en.path)
                except OSError:
                    os.rmdir(en.path)
            elif en.is_dir(follow_symlinks=False):
                freed += purge_dir(en.path)
                try:
                    os.rmdir(en.path)
                except OSError:
                    pass
            else:
                size = en.stat(follow_symlinks=False).st_size
                try:
                    os.chmod(en.path, stat.S_IWRITE)
                except OSError:
                    pass
                os.remove(en.path)
                freed += size
        except OSError:
            pass
    return freed


def recycle_size():
    class RB(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]
    info = RB()
    info.cbSize = ctypes.sizeof(RB)
    try:
        ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info))
        return max(0, info.i64Size)
    except Exception:
        return 0


def target_paths(raw):
    out = []
    for t in raw:
        if t:
            out.extend(glob.glob(t) or [])
    return out


def cat_size(d):
    total = 0
    for t in d["t"]:
        if t == "@recycle":
            total += recycle_size()
    for p in target_paths([t for t in d["t"] if t != "@recycle"]):
        total += walk_size(p) if os.path.isdir(p) else (os.path.getsize(p) if os.path.isfile(p) else 0)
    return total


def cat_clean(d):
    freed = 0
    for t in d["t"]:
        if t == "@recycle":
            before = recycle_size()
            try:
                ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x7)
                freed += before
            except Exception:
                pass
    for p in target_paths([t for t in d["t"] if t != "@recycle"]):
        if os.path.isdir(p):
            freed += purge_dir(p)
        elif os.path.isfile(p):
            try:
                size = os.path.getsize(p)
                os.chmod(p, stat.S_IWRITE)
                os.remove(p)
                freed += size
            except OSError:
                pass
    return freed


# ---------------------------------------------------------------- startup task for EBK itself
def startup_enabled():
    try:
        return run(["schtasks", "/query", "/tn", TASK], 15).returncode == 0
    except Exception:
        return False


def startup_script():
    if getattr(sys, "frozen", False):
        exe, args = sys.executable, None
    else:
        exe, args = sys.executable, os.path.abspath(__file__)
    action = "New-ScheduledTaskAction -Execute %s -WorkingDirectory %s" % (
        q(exe), q(os.path.dirname(exe)))
    if args:
        action += " -Argument %s" % q('"%s"' % args)
    return ("$ErrorActionPreference='Stop';"
            "$u=[Security.Principal.WindowsIdentity]::GetCurrent().Name;"
            "$a=" + action + ";"
            "$t=New-ScheduledTaskTrigger -AtLogOn -User $u;"
            "$p=New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Highest;"
            "$s=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-ExecutionTimeLimit ([TimeSpan]::Zero);"
            "Register-ScheduledTask -TaskName " + q(TASK) + " -Action $a -Trigger $t -Principal $p "
            "-Settings $s -Force | Out-Null")


# ---------------------------------------------------------------- API exposed to the page
def validate(t, on, val):
    p = t.get("p")
    if not on or p is None:
        return None
    if p["k"] == "ch":
        if val not in [o["v"] for o in p["o"]]:
            raise ValueError("That option isn't available")
        return val
    val = int(val)
    if val < p["min"] or val > p["max"]:
        raise ValueError("Value must be between %d and %d" % (p["min"], p["max"]))
    return val


class Api:
    # ---- settings
    def get_settings(self):
        s = load_settings()
        s["startup"] = startup_enabled()
        return s

    def set_setting(self, key, value):
        if key not in DEFAULTS:
            return {"ok": False}
        s = load_settings()
        s[key] = bool(value)
        try:
            save_settings(s)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def set_startup(self, enabled):
        try:
            if enabled:
                ps(startup_script())
            else:
                ps("Unregister-ScheduledTask -TaskName " + q(TASK) +
                   " -Confirm:$false -ErrorAction SilentlyContinue")
            now = startup_enabled()
            if bool(enabled) == now:
                return {"ok": True, "enabled": now,
                        "msg": "On. EBK will open when you sign in" if now else "Off. EBK won't open at sign in"}
            return {"ok": False, "enabled": now,
                    "msg": "Couldn't change it. Make sure EBK is running as administrator"}
        except Exception as e:
            return {"ok": False, "enabled": startup_enabled(), "msg": "Couldn't change it: %s" % e}

    # ---- system
    def sysinfo(self):
        info = {"logical": os.cpu_count() or 0, "cores": 0, "cpu": "", "gpu": "", "ram": 0, "build": 0}
        try:
            info["build"] = sys.getwindowsversion().build
        except Exception:
            pass
        try:
            class MS(ctypes.Structure):
                _fields_ = [("l", ctypes.c_ulong), ("m", ctypes.c_ulong), ("tp", ctypes.c_ulonglong), ("ap", ctypes.c_ulonglong),
                            ("tpf", ctypes.c_ulonglong), ("apf", ctypes.c_ulonglong), ("tv", ctypes.c_ulonglong),
                            ("av", ctypes.c_ulonglong), ("ae", ctypes.c_ulonglong)]
            m = MS()
            m.l = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            info["ram"] = round(m.tp / 2 ** 30)
        except Exception:
            pass
        try:
            r = ps("$p=@(Get-CimInstance Win32_Processor);$g=@(Get-CimInstance Win32_VideoController);"
                   "[pscustomobject]@{cpu=$p[0].Name;cores=($p|Measure-Object NumberOfCores -Sum).Sum;"
                   "threads=($p|Measure-Object NumberOfLogicalProcessors -Sum).Sum;gpu=$g[0].Name}|ConvertTo-Json -Compress", 30)
            d = json.loads(r.stdout.strip())
            info["cpu"] = (d.get("cpu") or "").strip()
            info["cores"] = int(d.get("cores") or 0)
            info["logical"] = int(d.get("threads") or info["logical"])
            info["gpu"] = (d.get("gpu") or "").strip()
        except Exception:
            pass
        return info

    def scan(self):
        out = {}
        with LOCK:
            cache = {}
            for t in TW:
                try:
                    out[t["id"]] = finish_state(t, cache)
                except Exception:
                    out[t["id"]] = {"on": False, "val": None, "src": "error"}
        return out

    def apply_tweak(self, tid, on, val=None):
        t = TBY.get(tid)
        if not t:
            return {"ok": False, "msg": "Unknown tweak"}
        on = bool(on)
        with LOCK:
            try:
                val = validate(t, on, val)
                touched = []
                ops = t["ops"]
                if on:
                    for o in ops:
                        do_on(o, val, touched)
                else:
                    for o in ops:
                        do_off(o)
                try:
                    st = detect(t)
                except Exception:
                    st = None
                ap = state()["applied"]
                if on:
                    ap[tid] = {"val": val}
                else:
                    ap.pop(tid, None)
                save_state()
                ok, msg = True, ("Applied" if on else "Restored")
                p = t.get("p")
                if st is None:
                    if on:
                        msg = "Applied (can't be read back to verify)"
                elif on:
                    if not st["on"]:
                        if p and p.get("df") == val:
                            msg = "Applied (same as the Windows default)"
                        else:
                            ok, msg = False, "Windows still reports it as off. A policy or Tamper Protection may be overriding it"
                    elif p and st.get("val") is not None and st["val"] != val:
                        ok, msg = False, "Windows kept a different value than the one set"
                elif st["on"]:
                    ok, msg = False, "Windows still reports it as on. Something may be overriding it"
                return {"ok": ok, "msg": msg, "restart": bool(t["restart"]) and ok}
            except PermissionError:
                return {"ok": False, "msg": "Windows said no. Run EBK as administrator"}
            except Exception as e:
                try:
                    save_state()
                except Exception:
                    pass
                return {"ok": False, "msg": str(e)[:160] or "Something went wrong"}

    def revert_all(self):
        fixed = failed = 0
        with LOCK:
            for tid in list(state()["applied"].keys()):
                r = self.apply_tweak(tid, False, None)
                if r["ok"]:
                    fixed += 1
                else:
                    failed += 1
        msg = "Restored %d tweak%s" % (fixed, "" if fixed == 1 else "s")
        if failed:
            msg += ", %d couldn't be restored" % failed
        if not fixed and not failed:
            msg = "Nothing to restore. EBK hasn't changed anything yet"
        return {"ok": failed == 0, "msg": msg}

    # ---- startup apps
    def list_apps(self):
        try:
            return {"ok": True, "apps": list_apps_impl()}
        except Exception as e:
            return {"ok": False, "apps": [], "msg": str(e)}

    def set_app(self, aid, enabled):
        try:
            set_app_impl(aid, bool(enabled))
            return {"ok": True, "msg": "Done"}
        except PermissionError:
            return {"ok": False, "msg": "Run EBK as administrator"}
        except Exception as e:
            return {"ok": False, "msg": str(e)[:140]}

    # ---- quick actions
    def flush_dns(self):
        try:
            r = run(["ipconfig", "/flushdns"])
            return {"ok": r.returncode == 0, "msg": "DNS cache flushed" if r.returncode == 0 else "Couldn't flush DNS"}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    def clean_temp(self):
        freed = 0
        for d in temp_defs()[:2]:
            for p in target_paths(d["t"]):
                freed += purge_dir(p)
        return {"ok": True, "msg": "Freed " + fmt(freed) + " of temp files"}

    def restore_point(self):
        script = ("$ErrorActionPreference='Stop';$w=$null;"
                  "Checkpoint-Computer -Description 'EBK restore point' -RestorePointType MODIFY_SETTINGS "
                  "-WarningVariable w -WarningAction SilentlyContinue;"
                  "if($w){exit 2}")
        try:
            r = ps(script, timeout=180)
            if r.returncode == 0:
                return {"ok": True, "msg": "Restore point created"}
            if r.returncode == 2:
                return {"ok": False, "recent": True, "msg": "Windows allows one restore point per 24 hours, and one was made recently"}
            return {"ok": False, "msg": "Couldn't create one. Check that System Protection is on for your drive"}
        except Exception as e:
            return {"ok": False, "msg": str(e)}

    # ---- temp cleaner
    def temp_list(self):
        return [{"i": i, "name": d["name"], "desc": d["desc"], "sel": d["sel"]} for i, d in enumerate(temp_defs())]

    def temp_size(self, i):
        try:
            return {"ok": True, "bytes": cat_size(temp_defs()[int(i)])}
        except Exception as e:
            return {"ok": False, "bytes": 0, "msg": str(e)}

    def temp_clean(self, i):
        try:
            return {"ok": True, "bytes": cat_clean(temp_defs()[int(i)])}
        except Exception as e:
            return {"ok": False, "bytes": 0, "msg": str(e)}


def main():
    import webview
    with open(resource("index.html"), "r", encoding="utf-8") as f:
        html = f.read()
    html = html.replace("/*EBK_SETTINGS*/{}", json.dumps(load_settings()))
    html = html.replace("/*EBK_CATALOG*/[]", json.dumps(public_catalog()).replace("</", "<\\/"))
    webview.create_window(
        "EBK Tweaking Software",
        html=html,
        js_api=Api(),
        width=1280,
        height=820,
        min_size=(940, 640),
        background_color="#050506",
    )
    webview.start()


if __name__ == "__main__":
    main()
