#!/usr/bin/python3
"""tp-gpu-vm 的設定檢查：libvirt hook 和每分鐘的 tp-vm-guard 共用。

守的是「GPU 伺服器（主機）和 VM 之間的界線」。它防的是設定錯誤，例如有人在 virt-manager 裡
幫 VM 加了主機的資料夾、把網路改成 NAT、把 VNC 開在 0.0.0.0、多直通了一個裝置；
不是用來防有 root 權限、故意繞過的人。

有 /etc/default/tp-vm-reserve（gpu-side.py 寫入）時，也守「保留給 VM 的資源」：
  GPU       保留的 GPU 只能給 tp-gpu-vm：其他 VM 不能直通它（或和它同一個 IOMMU 群組的裝置）。
  CPU       tp-gpu-vm 的執行緒只能跑在 VM_CPUS；GPU 伺服器其他的程式（system.slice、user.slice、
            init.scope）和其他 VM 只能用 HOST_CPUS。
  記憶體    tp-gpu-vm 用開機時保留的 2 MB 大分頁（HUGEPAGES 頁）；其他程式和其他 VM 都不能用大分頁。

用法：
  tp-vm-check.py hook <VM 名稱> <操作> <子操作> [額外]
      由 /etc/libvirt/hooks/qemu.d/tp-gpu-vm 呼叫，domain XML 從標準輸入進來。
      結束碼不是 0 時 libvirt 不會啟動 VM（libvirtd 重新連上執行中的 VM 時，則會把 VM 關掉）。
      其他 VM 只檢查：不能接到 tp-vm 網路；有保留設定時，啟動前（prepare、start、restore）還要只用
      HOST_CPUS、不用大分頁、不直通保留的 GPU。不符合時結束碼是 3。hook 只在結束碼是 3 時擋下其他 VM，
      這個程式出錯（結束碼 1、2）不影響其他 VM；tp-gpu-vm 則是結束碼不是 0 就不啟動。
      tp-gpu-vm 啟動前（prepare）還會：禁止其他程式用大分頁，大分頁不夠時加大分頁池（不夠就不啟動）；
      啟動後（started）把 QEMU 的 oom_score_adj 設成 -1000（記憶體不夠時，系統不會選它來結束）。
      這個模式不在標準輸出印任何東西（libvirt 會把它當成修改後的 XML），也不能呼叫 virsh
      （libvirtd 正在等 hook 結束，會卡住）。
  tp-vm-check.py guard
      由 tp-vm-guard.service 每分鐘呼叫：VM 在執行時，檢查它目前的設定、tp-vm 網路、tpvm0 上接了什麼。
      有問題時結束碼為 1，tp-vm-guard.service 接著把 VM 關掉（virsh destroy）。
      有保留設定時，也檢查保留的資源，能自動修正的就修正（「已修正：」），修不了的印「✗ 資源：」。
      資源的問題不會讓結束碼變成 1（不會因此關掉 VM）。
  tp-vm-check.py check <XML 檔，或 - 表示標準輸入>
      只檢查一份 domain XML，不做任何事，例如：
      sudo virsh dumpxml --inactive tp-gpu-vm | python3 -I /srv/tp-vm/tp-vm-check.py check -
      有保留設定時，tp-gpu-vm 的 XML 也要用保留給它的 CPU 和大分頁。
  tp-vm-check.py other <XML 檔，或 - 表示標準輸入>
      檢查其他 VM 的 domain XML 會不會用到保留給 tp-gpu-vm 的資源（hook 會擋下哪些），例如：
      sudo virsh dumpxml --inactive win10 | python3 -I /srv/tp-vm/tp-vm-check.py other -
"""
import os
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET

VM = 'tp-gpu-vm'
NET = 'tp-vm'
BRIDGE = 'tpvm0'
HOST_IP = '172.31.251.1'
BASE = '/srv/tp-vm'
HOOK = '/etc/libvirt/hooks/qemu.d/tp-gpu-vm'
DEFAULTS = '/etc/default/tp-vm-firewall'
IMAGES = '/var/lib/libvirt/images'
SYS_PCI = '/sys/bus/pci/devices'
SYS_NET = '/sys/class/net'
VIRSH = '/usr/bin/virsh'
OWNER = 0
EMULATORS = ('/usr/bin/qemu-system-x86_64', '/usr/bin/kvm')
GPU_VENDOR = '0x10de'                      # NVIDIA
CHARDEV_OK = ('pty', 'unix', 'null', 'vc', 'spicevmc', 'qemu-vdagent', 'dbus')
LOOPBACK = ('127.0.0.1', '::1', 'localhost', '')
HARMLESS = ('controller', 'video', 'sound', 'audio', 'memballoon', 'watchdog', 'panic', 'hub',
            'iommu', 'lease', 'nvram', 'redirfilter', 'crypto', 'pstore')
ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C.UTF-8'}
RESERVE = '/etc/default/tp-vm-reserve'
PROC = '/proc'
CGROUP = '/sys/fs/cgroup'
HUGE = '/sys/kernel/mm/hugepages/hugepages-2048kB'
RUN = '/run/libvirt/qemu'
SYSTEMCTL = '/usr/bin/systemctl'
SLICES = ('system.slice', 'user.slice', 'init.scope')   # GPU 伺服器上的程式都在這三個底下；VM 在 machine.slice
PF_KTHREAD = 0x00200000                                  # /proc/PID/stat 的 flags：核心執行緒

# 測試用：只在不是 root 時才讀這些環境變數；hook 和 systemd 都以 root 執行，不受影響
if os.environ.get('TP_VM_TEST') and os.getuid() != 0:
    BASE = os.environ.get('TP_VM_BASE', BASE)
    HOOK = os.environ.get('TP_VM_HOOK', HOOK)
    DEFAULTS = os.environ.get('TP_VM_DEFAULTS', DEFAULTS)
    IMAGES = os.environ.get('TP_VM_IMAGES', IMAGES)
    SYS_PCI = os.environ.get('TP_VM_SYS_PCI', SYS_PCI)
    SYS_NET = os.environ.get('TP_VM_SYS_NET', SYS_NET)
    VIRSH = os.environ.get('TP_VM_VIRSH', VIRSH)
    RESERVE = os.environ.get('TP_VM_RESERVE', RESERVE)
    PROC = os.environ.get('TP_VM_PROC', PROC)
    CGROUP = os.environ.get('TP_VM_CGROUP', CGROUP)
    HUGE = os.environ.get('TP_VM_HUGE', HUGE)
    RUN = os.environ.get('TP_VM_RUN', RUN)
    SYSTEMCTL = os.environ.get('TP_VM_SYSTEMCTL', SYSTEMCTL)
    OWNER = os.getuid()
FIREWALL = os.path.join(BASE, 'vm-firewall.sh')
FILES = (BASE, FIREWALL, os.path.join(BASE, 'tp-vm-check.py'), HOOK, DEFAULTS, RESERVE)


def say(msg):
    print('tp-vm-check: ' + msg, file=sys.stderr)


# ---------- 檔案權限：這些檔案以 root 身分執行，不能讓別人改 ----------

def check_files(errs):
    seen = set()
    for path in FILES:
        if path in (DEFAULTS, RESERVE) and not os.path.lexists(path):
            continue                                   # 沒有設定檔時 vm-firewall.sh 會自己報錯；沒有保留設定就不檢查資源
        p = path
        first = True
        while p not in seen:
            seen.add(p)
            try:
                st = os.lstat(p)
            except OSError as e:
                errs.append(f'讀不到 {p}：{e.strerror}')
                break
            if first:
                if st.st_uid != OWNER or st.st_mode & 0o022 or stat.S_ISLNK(st.st_mode):
                    errs.append(f'{p} 要屬於 root、不能是連結，而且只有 root 能寫入'
                                f'（目前擁有者 uid {st.st_uid}，權限 {stat.filemode(st.st_mode)}）')
            elif st.st_uid not in (0, OWNER) or (st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX):
                errs.append(f'上層目錄 {p} 別人可以寫入（權限 {stat.filemode(st.st_mode)}），'
                            f'裡面的檔案可能被換掉')
            first = False
            parent = os.path.dirname(p)
            if parent == p:
                break
            p = parent


# ---------- domain XML ----------

def image_path_ok(path):
    # 兩邊都解開連結再比：管理員可能把 /var/lib/libvirt/images 連到別顆比較大的磁碟
    return os.path.realpath(path).startswith(os.path.realpath(IMAGES) + '/')


def pci_addr(addr):
    return '%04x:%02x:%02x.%x' % tuple(int(addr.get(k, '0'), 0)
                                        for k in ('domain', 'bus', 'slot', 'function'))


def read_sys(path):
    with open(path) as f:
        return f.read().strip()


def uses_tp_vm(root):
    """其他 VM：有沒有任何網路介面接到 tp-vm 網路或 tpvm0。"""
    devices = root.find('devices')
    for iface in (devices.findall('interface') if devices is not None else []):
        src = iface.find('source')
        if src is not None and (NET in src.attrib.values() or BRIDGE in src.attrib.values()):
            return True
    return False


def check_domain(root, live, errs, warns):
    if root.tag != 'domain':
        errs.append('這不是 libvirt 的 domain XML')
        return

    def no_extensions(el):
        for ch in el:
            if el is root and ch.tag == 'metadata':
                continue                               # virt-install 在這裡放 libosinfo 的資料，無害
            if ch.tag.startswith('{'):
                errs.append(f'不允許 libvirt 以外的擴充設定 {ch.tag}'
                            '（例如 qemu:commandline 可以讓 QEMU 加上任意參數）')
                continue
            no_extensions(ch)
    no_extensions(root)

    for sl in root.findall('seclabel'):
        if sl.get('type') == 'none':
            errs.append('VM 沒有 AppArmor／DAC 的隔離（seclabel type="none"）；'
                        '請確認 /etc/libvirt/qemu.conf 沒有把 security_driver 設成 none')

    devices = root.find('devices')
    if devices is None:
        return
    for dev in devices:
        tag = dev.tag
        kind = dev.get('type')
        if tag == 'emulator':
            if (dev.text or '').strip() not in EMULATORS:
                errs.append(f'模擬器只能是 {" 或 ".join(EMULATORS)}，目前是 {(dev.text or "").strip()}')
        elif tag == 'disk':
            if kind != 'file':
                errs.append(f'磁碟只能用 {IMAGES} 裡的映像檔（type="file"），不能是 type="{kind}"'
                            '（block 會把主機的磁碟給 VM，network／volume 會接到別的儲存空間）')
            if dev.get('device', 'disk') not in ('disk', 'cdrom'):
                errs.append(f'磁碟的 device 只能是 disk 或 cdrom，不能是 {dev.get("device")}')
            for bs in dev.iter('backingStore'):
                if bs.get('type') not in (None, 'file'):
                    errs.append(f'磁碟的 backingStore 只能是映像檔，不能是 type="{bs.get("type")}"')
            for src in dev.iter('source'):
                f = src.get('file')
                if f is not None:
                    if not image_path_ok(f):
                        errs.append(f'磁碟映像檔要放在 {IMAGES} 裡：{f}')
                elif src.attrib:
                    errs.append(f'磁碟只能用映像檔：<source {" ".join(src.attrib)}>')
        elif tag == 'filesystem':
            errs.append('不能把主機的資料夾分享給 VM（<filesystem>，virtiofs／9p）')
        elif tag == 'shmem':
            errs.append('VM 和主機之間不能有共用記憶體（<shmem>）')
        elif tag == 'vsock':
            errs.append('VM 和主機之間不能有 vsock（<vsock>）')
        elif tag == 'smartcard':
            errs.append('不能把主機的智慧卡給 VM（<smartcard>）')
        elif tag == 'hostdev':
            if dev.get('mode', 'subsystem') != 'subsystem' or kind != 'pci':
                errs.append(f'只能直通 PCI 的 GPU，不能直通 mode="{dev.get("mode")}" type="{kind}" 的裝置')
                continue
            a = dev.find('source/address')
            if a is None:
                errs.append('直通的 PCI 裝置沒有位址')
                continue
            try:
                addr = pci_addr(a)
            except ValueError:
                errs.append(f'看不懂直通裝置的位址：{a.attrib}')
                continue
            try:
                vendor = read_sys(os.path.join(SYS_PCI, addr, 'vendor'))
                cls = read_sys(os.path.join(SYS_PCI, addr, 'class'))
            except OSError:
                errs.append(f'主機上找不到直通的 PCI 裝置 {addr}')
                continue
            if vendor != GPU_VENDOR or not (cls.startswith('0x03') or cls.startswith('0x0403')):
                errs.append(f'只能直通 NVIDIA GPU 和它的音效功能；{addr} 是 vendor {vendor}、class {cls}'
                            '（例如網卡、磁碟控制器、USB 控制器都不行）')
        elif tag == 'interface':
            src = dev.find('source')
            if kind != 'network' or src is None or src.get('network') != NET:
                where = '' if src is None else ' ' + ' '.join(f'{k}="{v}"' for k, v in src.attrib.items())
                errs.append(f'網路介面只能接 {NET} 網路；目前是 type="{kind}"{where}'
                            '（NAT、橋接、直通網卡都會讓 VM 連得到外面）')
            elif src.get('bridge') not in (None, BRIDGE):
                errs.append(f'{NET} 網路的橋接介面應該是 {BRIDGE}，目前是 {src.get("bridge")}')
        elif tag in ('serial', 'parallel', 'console', 'channel', 'redirdev'):
            if kind not in CHARDEV_OK:
                errs.append(f'<{tag} type="{kind}"> 會把 VM 接到主機的網路埠、檔案或裝置；'
                            f'只允許 {", ".join(CHARDEV_OK)}')
            elif kind == 'unix':
                src = dev.find('source')
                if src is not None and src.get('mode', 'bind') != 'bind':
                    errs.append(f'<{tag} type="unix"> 不能連到主機上已經存在的 socket（mode="connect"）：'
                                f'{src.get("path")}')
        elif tag == 'graphics':
            if kind in ('vnc', 'spice'):
                addrs = [dev.get('listen')] if dev.get('listen') is not None else []
                for lst in dev.findall('listen'):
                    lt = lst.get('type')
                    if lt == 'address':
                        addrs.append(lst.get('address', ''))
                    elif lt not in ('socket', 'none'):
                        errs.append(f'畫面（{kind}）只能聽本機位址或 socket，不能用 listen type="{lt}"')
                for a in addrs:
                    if a not in LOOPBACK:
                        errs.append(f'畫面（{kind}）只能聽 127.0.0.1，不能聽 {a}（別人可以連進 VM 的畫面）')
            elif kind not in ('egl-headless', 'dbus'):
                errs.append(f'不支援 <graphics type="{kind}">')
        elif tag == 'input':
            if kind in ('passthrough', 'evdev'):
                errs.append(f'不能把主機的輸入裝置給 VM（<input type="{kind}">）')
        elif tag == 'tpm':
            b = dev.find('backend')
            if b is not None and b.get('type') == 'passthrough':
                errs.append('不能把主機的 TPM 給 VM（backend type="passthrough"）')
        elif tag == 'rng':
            b = dev.find('backend')
            if b is not None and b.get('model') not in ('random', 'builtin'):
                errs.append(f'亂數來源只能是 random 或 builtin，不能是 {b.get("model")}')
        elif tag == 'memory':
            if dev.get('model') in ('nvdimm', 'virtio-pmem') or dev.find('source/path') is not None:
                errs.append(f'不能把主機的檔案當成 VM 的記憶體（<memory model="{dev.get("model")}">）')
        elif tag not in HARMLESS:
            warns.append(f'不認得的裝置 <{tag}>，請確認它不會把主機的資源給 VM')


def bridge_ports(root, errs):
    """guard：tpvm0 上只能接這台 VM 的網路介面（不能有實體網卡或其他 VM）。"""
    brif = os.path.join(SYS_NET, BRIDGE, 'brif')
    mine = set()
    devices = root.find('devices')
    for iface in (devices.findall('interface') if devices is not None else []):
        t = iface.find('target')
        if t is not None and t.get('dev'):
            mine.add(t.get('dev'))
    if not os.path.isdir(brif):
        if mine:
            errs.append(f'VM 正在執行，但主機上沒有 {BRIDGE} 這個橋接介面')
        return
    for port in sorted(os.listdir(brif)):
        if port not in mine and port != BRIDGE + '-nic':
            errs.append(f'{BRIDGE} 上接了 {port}：這個橋接介面只能接 {VM}（實體網卡或其他 VM 接上來，'
                        '就能繞過主機的防火牆直接連到 VM）')


def check_network(root, errs):
    if root.tag != 'network':
        errs.append(f'讀不到 {NET} 網路的設定')
        return
    if root.find('forward') is not None:
        errs.append(f'{NET} 網路不能有 <forward>（NAT、路由、橋接都會讓 VM 連得出去）')
    dns = root.findall("dns")
    if len(dns) != 1 or dns[0].get("enable") != "no" or len(dns[0]) or root.find("domain") is not None:
        errs.append("隔離網路必須明確停用 DNS，不允許搜尋網域或轉送設定")
    br = root.find('bridge')
    if br is None or br.get('name') != BRIDGE:
        errs.append(f'{NET} 網路的橋接介面要叫 {BRIDGE}')
    ips = root.findall('ip')
    if len(ips) != 1:
        errs.append(f'{NET} 網路只能有一個 IPv4 位址 {HOST_IP}/30（不能有 IPv6）')
    else:
        ip = ips[0]
        if (ip.get('family', 'ipv4') != 'ipv4' or ip.get('address') != HOST_IP
                or not (ip.get('netmask') == '255.255.255.252' or ip.get('prefix') == '30')):
            errs.append(f'{NET} 網路的位址要是 {HOST_IP}/30')
        if ip.find('dhcp') is not None or ip.find('tftp') is not None:
            errs.append(f'{NET} 網路不能有 DHCP／TFTP')
    for tag in ('portgroup', 'route', 'virtualport'):
        if root.find(tag) is not None:
            errs.append(f'{NET} 網路不能有 <{tag}>')


def parse(text, what, errs):
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        errs.append(f'{what} 不是正確的 XML：{e}')
        return None


def report(errs, warns, who):
    for w in warns:
        say('注意：' + w)
    for e in errs:
        say('✗ ' + e)
    if errs:
        say(f'{who}：{len(errs)} 個問題')
    return 1 if errs else 0


# ---------- 保留給 VM 的資源（/etc/default/tp-vm-reserve）----------

def cpulist(text):
    """「0-3,8,^2」→ {0, 1, 3, 8}（libvirt 和 /sys 的寫法）。格式不對時丟出 ValueError。"""
    add, rm = set(), set()
    for part in (text or '').split(','):
        part = part.strip()
        if not part:
            continue
        target = add
        if part.startswith('^'):
            target, part = rm, part[1:]
        a, _, b = part.partition('-')
        lo, hi = int(a), int(b or a)
        if not 0 <= lo <= hi:
            raise ValueError(part)
        target.update(range(lo, hi + 1))
    return add - rm


def cpustr(cpus):
    """{0, 1, 2, 3, 8} → 「0-3,8」。"""
    cpus, parts, i = sorted(cpus), [], 0
    while i < len(cpus):
        j = i
        while j + 1 < len(cpus) and cpus[j + 1] == cpus[j] + 1:
            j += 1
        parts.append(str(cpus[i]) if i == j else f'{cpus[i]}-{cpus[j]}')
        i = j + 1
    return ','.join(parts)


UNITS = {'b': 1 / 1024, 'bytes': 1 / 1024, 'KB': 1000 / 1024, 'k': 1, 'KiB': 1, 'MB': 1e6 / 1024, 'M': 1024,
         'MiB': 1024, 'GB': 1e9 / 1024, 'G': 1024 ** 2, 'GiB': 1024 ** 2, 'TB': 1e12 / 1024, 'T': 1024 ** 3,
         'TiB': 1024 ** 3}


def kib(value, unit):
    return int(float(value) * UNITS[unit or 'KiB'])


def write(path, text):
    with open(path, 'w') as f:
        f.write(text)


def load_reserve(errs):
    """保留設定：{'gpu': [PCI 位址], 'vm': CPU 集合, 'host': CPU 集合, 'pages': 大分頁數}；沒有設定檔時是 None。"""
    try:
        with open(RESERVE) as f:
            text = f.read()
    except FileNotFoundError:
        return None
    except OSError as e:
        errs.append(f'讀不到 {RESERVE}：{e.strerror}')
        return None
    v = {}
    for line in text.splitlines():
        k, sep, val = line.strip().partition('=')
        if sep and not k.startswith('#'):
            v[k.strip()] = val.strip().strip('"')
    try:
        res = {'gpu': [a.strip() for a in v.get('GPU', '').split(',') if a.strip()],
               'vm': cpulist(v['VM_CPUS']), 'host': cpulist(v['HOST_CPUS']), 'pages': int(v.get('HUGEPAGES') or 0)}
    except (KeyError, ValueError):
        errs.append(f'{RESERVE} 的格式不對（要有 VM_CPUS 和 HOST_CPUS，例如 VM_CPUS=0-15,24-31）')
        return None
    if not res['vm'] or not res['host'] or res['vm'] & res['host'] or res['pages'] < 0:
        errs.append(f'{RESERVE}：VM_CPUS 和 HOST_CPUS 都不能是空的，也不能重疊')
        return None
    return res


def thread_cpus(root):
    """VM 的每個執行緒（vCPU、模擬器、I/O 執行緒）可以跑在哪些 CPU：[(說明, CPU 集合)]，None 是不限。
    沒有 <vcpupin>、<emulatorpin>、<iothreadpin> 的執行緒照 <vcpu cpuset>；placement='auto' 由 numad 決定，當成不限。"""
    v = root.find('vcpu')
    n = int((v.text or '1').strip()) if v is not None and (v.text or '').strip().isdigit() else 1
    base = None
    if v is not None and v.get('placement') != 'auto' and v.get('cpuset'):
        base = cpulist(v.get('cpuset'))
    pins, io_pins, emu = {}, {}, None
    ct = root.find('cputune')
    if ct is not None:
        for p in ct.findall('vcpupin'):
            pins[int(p.get('vcpu', '-1'))] = cpulist(p.get('cpuset'))
        for p in ct.findall('iothreadpin'):
            io_pins[int(p.get('iothread', '-1'))] = cpulist(p.get('cpuset'))
        e = ct.find('emulatorpin')
        if e is not None:
            emu = cpulist(e.get('cpuset'))
    out = [(f'vCPU {i}', pins.get(i, base)) for i in range(n)]
    out.append(('模擬器執行緒', emu if emu is not None else base))
    ids = [int(x.get('id', '0')) for x in root.findall('iothreadids/iothread')]
    io = root.find('iothreads')
    if not ids and io is not None and (io.text or '').strip().isdigit():
        ids = list(range(1, int(io.text.strip()) + 1))
    out += [(f'I/O 執行緒 {i}', io_pins.get(i, base)) for i in ids]
    return out


def cpu_problems(root, allowed):
    """不在 allowed 裡的執行緒，依「可以跑在哪裡」分組說明。"""
    bad = {}
    for what, cpus in thread_cpus(root):
        if cpus is None or not cpus <= allowed:
            bad.setdefault('所有 CPU' if cpus is None else 'CPU ' + cpustr(cpus), []).append(what)
    return [f'{len(w)} 個執行緒（{w[0]}{" 等" if len(w) > 1 else ""}）可以跑在{where}' for where, w in bad.items()]


def iommu_group(addr):
    link = os.path.join(SYS_PCI, addr, 'iommu_group')
    return os.path.basename(os.path.realpath(link)) if os.path.lexists(link) else None


def vm_reserve_problems(root, res):
    """tp-gpu-vm 要用保留給它的 CPU 和大分頁。"""
    out = [f'{p}：要限制在保留給它的 CPU {cpustr(res["vm"])}' for p in cpu_problems(root, res['vm'])]
    if res['pages']:
        hp = root.find('memoryBacking/hugepages')
        if hp is None:
            out.append('沒有用保留給它的記憶體（要有 <memoryBacking><hugepages/></memoryBacking>）')
        elif any(kib(p.get('size', '0'), p.get('unit')) != 2048 for p in hp.findall('page')):
            out.append('大分頁要用 2 MB 的（保留的是 2 MB 的大分頁）')
        mem = root.find('memory')
        if mem is not None and kib(mem.text, mem.get('unit')) > res['pages'] * 2048:
            out.append(f'記憶體（{kib(mem.text, mem.get("unit")) // 1024} MiB）比保留的大分頁'
                       f'（{res["pages"] * 2} MiB）多')
    return out


def other_problems(root, res):
    """其他 VM：不能用保留給 tp-gpu-vm 的 CPU、大分頁、GPU。"""
    out = [f'{p}：要限制在 GPU 伺服器自己的 CPU {cpustr(res["host"])}（其他的保留給 {VM}）'
           for p in cpu_problems(root, res['host'])]
    if root.find('memoryBacking/hugepages') is not None:
        out.append(f'不能用大分頁（hugepages）：大分頁是保留給 {VM} 的記憶體')
    groups = {g for g in map(iommu_group, res['gpu']) if g}
    devices = root.find('devices')
    for dev in (list(devices) if devices is not None else []):
        if dev.tag not in ('hostdev', 'interface') or dev.get('type') not in ('pci', 'hostdev'):
            continue
        a = dev.find('source/address')
        try:
            addr = pci_addr(a) if a is not None else None
        except ValueError:
            continue
        if addr and (addr in res['gpu'] or iommu_group(addr) in groups):
            out.append(f'不能直通 {addr}：它是保留給 {VM} 的 GPU（或和那張 GPU 在同一個 IOMMU 群組）')
    return out


def proc_ids():
    try:
        return sorted(int(p) for p in os.listdir(PROC) if p.isdigit())
    except OSError:
        return []


def proc_status(pid, tid=None):
    path = os.path.join(PROC, str(pid), *(('task', str(tid)) if tid else ()), 'status')
    out = {}
    try:
        with open(path, errors='replace') as f:
            for line in f:
                k, _, v = line.partition(':')
                out[k] = v.strip()
    except OSError:
        pass
    return out


def is_kthread(pid):
    try:
        with open(os.path.join(PROC, str(pid), 'stat')) as f:
            fields = f.read().rpartition(')')[2].split()
        return bool(int(fields[6]) & PF_KTHREAD)
    except (OSError, ValueError, IndexError):
        return True                                    # 已經結束的程式也當成不用管


def qemu_pid():
    """tp-gpu-vm 的 QEMU（libvirt 寫在 /run/libvirt/qemu/tp-gpu-vm.pid）。"""
    try:
        with open(os.path.join(RUN, VM + '.pid')) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    return pid if os.path.isdir(os.path.join(PROC, str(pid))) else None


def cpu_intruders(res, qemu):
    """可以跑在保留給 VM 的 CPU 上的程式（核心執行緒、tp-gpu-vm 的 QEMU 不算）：['名稱（PID n）']。"""
    out = []
    for pid in proc_ids():
        if pid == qemu or is_kthread(pid):
            continue
        try:
            tids = os.listdir(os.path.join(PROC, str(pid), 'task'))
        except OSError:
            continue
        for tid in tids:
            st = proc_status(pid, tid)
            try:
                allowed = cpulist(st.get('Cpus_allowed_list', ''))
            except ValueError:
                continue
            if allowed & res['vm']:
                out.append(f'{proc_status(pid).get("Name", "?")}（PID {pid}）')
                break
    return out


def hugetlb_users(skip):
    out = []
    for pid in proc_ids():
        kb = proc_status(pid).get('HugetlbPages', '0 kB').split()[0]
        if pid != skip and kb.isdigit() and int(kb):
            out.append(f'{proc_status(pid).get("Name", "?")}（PID {pid}，{int(kb) // 1024} MiB）')
    return out


def huge(name):
    with open(os.path.join(HUGE, name)) as f:
        return int(f.read().strip())


def ensure_pool(need):
    """VM 啟動前：大分頁池裡至少要有 need 頁可以用。不夠時加大分頁池；還是不夠時回傳說明。"""
    def avail():
        return huge('free_hugepages') - huge('resv_hugepages')
    if avail() >= need:
        return None
    target = huge('nr_hugepages') + need - avail()
    for again in (False, True):
        if again:
            try:
                write(os.path.join(PROC, 'sys', 'vm', 'compact_memory'), '1')   # 整理記憶體，湊出連續的 2 MB
            except OSError:
                pass
        write(os.path.join(HUGE, 'nr_hugepages'), str(target))
        if avail() >= need:
            return None
    users = hugetlb_users(None)
    return (f'保留給 {VM} 的記憶體不夠：要 {need} 個 2 MB 的大分頁，現在只有 {avail()} 個可以用'
            + (f'（在用大分頁的程式：{"、".join(users)}）' if users else '（記憶體可能太零碎）')
            + '。請重新開機 GPU 伺服器：開機時就會保留好（/etc/sysctl.d/90-tp-hugepages.conf）')


def keep_pool(pages, fixed, probs):
    """VM 關著時：大分頁池也要維持保留的大小（例如開機時沒有配足、有人手動調小）。"""
    nr = huge('nr_hugepages')
    if nr >= pages:
        return
    write(os.path.join(HUGE, 'nr_hugepages'), str(pages))
    got = huge('nr_hugepages')
    if got >= pages:
        fixed.append(f'大分頁從 {nr} 個加回保留的 {pages} 個（{VM} 關著時也保留給它）')
    else:
        probs.append(f'保留給 {VM} 的記憶體不夠：大分頁只配到 {got} 個（要 {pages} 個），記憶體可能太零碎。'
                     '請重新開機 GPU 伺服器：開機時就會保留好（/etc/sysctl.d/90-tp-hugepages.conf）')


def hugetlb_limits(fixed, probs):
    """GPU 伺服器上的程式（system.slice、user.slice、init.scope）不能用大分頁：hugetlb 的上限設成 0。"""
    try:
        controllers = read_sys(os.path.join(CGROUP, 'cgroup.controllers')).split()
    except OSError:
        controllers = []                               # 不是 cgroup v2
    if 'hugetlb' not in controllers:
        probs.append('核心沒有 cgroup v2 的 hugetlb 控制器：沒辦法禁止其他程式使用大分頁')
        return
    ctl = os.path.join(CGROUP, 'cgroup.subtree_control')
    try:
        if 'hugetlb' not in read_sys(ctl).split():
            write(ctl, '+hugetlb')
            fixed.append('啟用 cgroup 的 hugetlb 控制器')
    except OSError as e:
        probs.append(f'沒辦法啟用 cgroup 的 hugetlb 控制器（{e.strerror}）')
        return
    for s in SLICES:
        for f in ('hugetlb.2MB.max', 'hugetlb.2MB.rsvd.max'):
            p = os.path.join(CGROUP, s, f)
            if not os.path.exists(p):
                continue
            try:
                if read_sys(p) != '0':
                    write(p, '0')
                    fixed.append(f'{s} 不能用大分頁（{f} = 0）')
            except OSError as e:
                probs.append(f'{s} 的 {f} 設不成 0（{e.strerror}）：可能有程式正在用大分頁')


def cpu_confine(res, fixed, probs):
    """GPU 伺服器上的程式只能用 HOST_CPUS（systemd 的 AllowedCPUs，重新開機後也有效）。"""
    host = cpustr(res['host'])

    def effective(s):
        try:
            return cpulist(read_sys(os.path.join(CGROUP, s, 'cpuset.cpus.effective')))
        except (OSError, ValueError):
            return set()                               # cpuset 控制器還沒啟用
    for s in SLICES:
        eff = effective(s)
        if eff and eff <= res['host']:
            continue
        r = subprocess.run([SYSTEMCTL, 'set-property', s, 'AllowedCPUs=' + host], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, env=ENV, timeout=60)
        eff = effective(s)
        if r.returncode == 0 and eff and eff <= res['host']:
            fixed.append(f'{s} 的程式限制在 CPU {host}（systemctl set-property {s} AllowedCPUs={host}）')
        elif r.returncode == 0:
            probs.append(f'{s} 設了 AllowedCPUs={host}，但沒有生效（cpuset.cpus.effective：{cpustr(eff) or "沒有"}）')
        else:
            probs.append(f'{s} 的程式沒辦法限制在 CPU {host}：{r.stderr.strip() or "結束碼 " + str(r.returncode)}')


def gpu_reserved(res, qemu, probs):
    """保留的 GPU 要由 vfio-pci 控制，而且只有 tp-gpu-vm 的 QEMU 開著它（/dev/vfio/群組）。"""
    groups = set()
    for a in res['gpu']:
        link = os.path.join(SYS_PCI, a, 'driver')
        drv = os.path.basename(os.path.realpath(link)) if os.path.lexists(link) else None
        if drv != 'vfio-pci':
            probs.append(f'保留給 {VM} 的 GPU {a} 現在由 {drv or "（沒有驅動）"} 控制，應該是 vfio-pci：'
                         'GPU 伺服器自己可能在用它')
        g = iommu_group(a)
        if g:
            groups.add(g)
    for pid in proc_ids():
        if pid == qemu:
            continue
        try:
            fds = os.listdir(os.path.join(PROC, str(pid), 'fd'))
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(os.path.join(PROC, str(pid), 'fd', fd))
            except OSError:
                continue
            if target.startswith('/dev/vfio/') and target[10:] in groups:
                probs.append(f'{proc_status(pid).get("Name", "?")}（PID {pid}）開著保留給 {VM} 的 GPU（{target}）')
                break


def protect_qemu(pid, fixed, probs):
    """記憶體不夠時，系統不要選 tp-gpu-vm 的 QEMU 來結束。"""
    p = os.path.join(PROC, str(pid), 'oom_score_adj')
    try:
        if read_sys(p) != '-1000':
            write(p, '-1000')
            fixed.append(f'記憶體不夠時，系統不會選 {VM} 的 QEMU（PID {pid}）來結束（oom_score_adj = -1000）')
    except OSError as e:
        probs.append(f'設不了 {VM} 的 QEMU 的 oom_score_adj：{e.strerror}')


def resources(res, running, root, fixed, probs):
    """guard：保留給 VM 的 GPU、CPU、記憶體有沒有被別的程式用；能修正的就修正。"""
    qemu = qemu_pid() if running else None
    cpu_confine(res, fixed, probs)
    who = cpu_intruders(res, qemu)
    if who:
        probs.append(f'{len(who)} 個程式可以跑在保留給 {VM} 的 CPU（{cpustr(res["vm"])}）上：'
                     + '、'.join(who[:5]) + (' 等' if len(who) > 5 else ''))
    if res['pages']:
        hugetlb_limits(fixed, probs)
        users = hugetlb_users(qemu)
        if users:
            probs.append(f'這些程式在用大分頁（保留給 {VM} 的記憶體）：' + '、'.join(users))
        if not running:
            keep_pool(res['pages'], fixed, probs)
    if running and root is not None:
        p = vm_reserve_problems(root, res)
        if p:
            probs.append(f'{VM} 還沒用上保留的資源（VM 重新啟動後才生效）：' + '；'.join(p))
        if qemu:
            protect_qemu(qemu, fixed, probs)
    gpu_reserved(res, qemu, probs)


# ---------- 三種模式 ----------

def hook(args):
    sys.stdout = sys.stderr                     # hook 的標準輸出會被 libvirt 當成 XML，一律不用
    name, op, sub = (list(args) + ['-', '-', '-'])[:3]
    data = sys.stdin.read()
    if name != VM:
        if sub == 'begin' and data.strip():
            try:
                root = ET.fromstring(data)
            except ET.ParseError:
                return 0
            if uses_tp_vm(root):
                say(f'✗ {name} 不能接到 {NET} 網路或 {BRIDGE}：那是 {VM} 專用的隔離網路')
                return 3                        # hook 只在 3 時擋下其他 VM
            # 保留給 tp-gpu-vm 的資源：只在啟動前檢查（reconnect 時擋下會把執行中的 VM 關掉）
            res = load_reserve([]) if op in ('prepare', 'start', 'restore') else None
            probs = other_problems(root, res) if res else []
            if probs:
                for p in probs:
                    say(f'✗ {name}：{p}')
                say(f'{name} 不會啟動。限制它的 CPU：sudo virt-xml {name} --edit --vcpus cpuset={cpustr(res["host"])}'
                    f'（有 <cputune> 的 vcpupin、emulatorpin、iothreadpin 時也要改）；'
                    f'大分頁、直通的裝置用 sudo virsh edit {name} 拿掉')
                return 3
        return 0
    if op in ('migrate', 'attach'):
        say(f'✗ {VM} 不能遷移或附加到外部的 QEMU（操作：{op}）')
        return 1
    if sub != 'begin' or op not in ('prepare', 'start', 'started', 'restore', 'reconnect'):
        return 0
    errs, warns = [], []
    check_files(errs)
    res = load_reserve(errs)
    if op in ('prepare', 'restore', 'reconnect'):
        r = subprocess.run(['/bin/sh', FIREWALL, 'apply'], stdin=subprocess.DEVNULL,
                           stdout=2, stderr=2, env=ENV)
        if r.returncode != 0:
            errs.append(f'主機的防火牆（{FIREWALL}）沒有套用成功')
    root = parse(data, 'libvirt 傳來的 domain XML', errs)
    if root is not None:
        check_domain(root, op in ('started', 'reconnect'), errs, warns)
        if res and op in ('prepare', 'start', 'restore'):
            p = vm_reserve_problems(root, res)
            errs += p
            if p:
                warns.append('在 GPU 伺服器執行 sudo python3 -I gpu-side.py gpu，選「VM 的 CPU 和記憶體」，'
                             '會照保留的設定改好 VM')
    if res and root is not None and not errs and op == 'prepare':
        fixed, probs = [], []
        try:
            hugetlb_limits(fixed, probs)
        except OSError as e:
            probs.append(f'沒辦法禁止其他程式用大分頁：{e}')
        warns += probs
        mem = root.find('memory')
        if res['pages'] and mem is not None:
            try:
                err = ensure_pool(-(-kib(mem.text, mem.get('unit')) // 2048))
            except OSError as e:
                err = f'沒辦法準備大分頁：{e}'
            if err:
                errs.append(err)
    if res and op == 'started':
        fixed, probs = [], []
        pid = qemu_pid()
        if pid:
            protect_qemu(pid, fixed, probs)
        warns += probs
    rc = report(errs, warns, f'{VM}（{op}）')
    if rc:
        say(f'{VM} 不會啟動。修正後再執行 sudo virsh start {VM}')
    return rc


def virsh(*args):
    return subprocess.run([VIRSH, '-c', 'qemu:///system', *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, env=ENV, timeout=60)


def guard():
    errs, warns, fixed, probs = [], [], [], []
    check_files(errs)
    res = load_reserve(probs)                           # 保留設定的問題不關掉 VM（不影響結束碼）
    st = virsh('domstate', VM)
    if st.returncode != 0 and 'failed to get domain' not in st.stderr:
        errs.append('virsh domstate 失敗：' + st.stderr.strip())
        return report(errs, warns, 'guard')
    state = st.stdout.strip() if st.returncode == 0 else '還沒有建立'
    running = st.returncode == 0 and state not in ('shut off', 'crashed')
    root = None
    if running:
        x = virsh('dumpxml', VM)
        root = parse(x.stdout, f'{VM} 的 XML', errs) if x.returncode == 0 else None
        if x.returncode != 0:
            errs.append('virsh dumpxml 失敗：' + x.stderr.strip())
        if root is not None:
            check_domain(root, True, errs, warns)
            bridge_ports(root, errs)
        n = virsh('net-dumpxml', NET)
        if n.returncode != 0:
            errs.append(f'virsh net-dumpxml {NET} 失敗：' + n.stderr.strip())
        else:
            net = parse(n.stdout, f'{NET} 網路的 XML', errs)
            if net is not None:
                check_network(net, errs)
    if res:
        try:
            resources(res, running, root, fixed, probs)
        except Exception as e:                          # 資源的檢查出錯不能讓 VM 被關掉
            probs.append(f'檢查保留的資源時發生錯誤：{type(e).__name__}: {e}')
    rc = report(errs, warns, f'{VM}（{state}）')
    for f in fixed:
        say('已修正：' + f)
    for p in probs:
        say('✗ 資源：' + p)
    if rc and running:
        say(f'tp-vm-guard 會把 {VM} 關掉（virsh destroy）。修正後再執行 sudo virsh start {VM}')
    elif not rc and sys.stdout.isatty():
        if running:
            print(f'{VM}（{state}）：設定、{NET} 網路、{BRIDGE} 都符合。')
        if res and not probs:
            print(f'保留給 {VM} 的 GPU、CPU（{cpustr(res["vm"])}）、記憶體（{res["pages"] * 2 // 1024} GiB 的大分頁）'
                  '沒有被別的程式使用。')
    return rc


def check(path):
    errs, warns = [], []
    text = sys.stdin.read() if path == '-' else open(path).read()
    root = parse(text, path, errs)
    if root is not None:
        if root.tag == 'network':
            check_network(root, errs)
        else:
            check_domain(root, False, errs, warns)
            res = load_reserve(errs)
            if res and (root.findtext('name') or '').strip() == VM:
                errs += vm_reserve_problems(root, res)
    rc = report(errs, warns, path)
    if not rc:
        print('沒有發現問題。')
    return rc


def other(path):
    """其他 VM：hook 在它啟動前會檢查的項目（不能接 tp-vm 網路、不能用保留給 tp-gpu-vm 的資源）。"""
    errs = []
    text = sys.stdin.read() if path == '-' else open(path).read()
    root = parse(text, path, errs)
    res = load_reserve(errs)
    if root is not None:
        if uses_tp_vm(root):
            errs.append(f'不能接到 {NET} 網路或 {BRIDGE}：那是 {VM} 專用的隔離網路')
        if res:
            errs += other_problems(root, res)
    rc = report(errs, [], path)
    if not rc:
        print('沒有發現問題。' if res else f'沒有發現問題（還沒有保留設定 {RESERVE}）。')
    return rc


def main(argv):
    try:
        if len(argv) >= 2 and argv[1] == 'hook':
            return hook(argv[2:])
        if argv[1:] == ['guard']:
            return guard()
        if len(argv) == 3 and argv[1] == 'check':
            return check(argv[2])
        if len(argv) == 3 and argv[1] == 'other':
            return other(argv[2])
    except Exception as e:                      # 檢查不了就當成不通過：寧可不啟動或關掉 VM
        say(f'✗ 檢查時發生錯誤（當成不通過）：{type(e).__name__}: {e}')
        return 1
    print(__doc__.split('用法：', 1)[1], file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
