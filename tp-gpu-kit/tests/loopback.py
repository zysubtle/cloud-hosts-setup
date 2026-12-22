"""Linux-only, disposable non-root test account. No external listeners or machine changes."""
from pathlib import Path
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import pwd
import pty
import select
import struct
import termios
import fcntl
import re
import shutil
import signal
import socket
import subprocess as sp
import sys
import tempfile
import time
import zipfile
from unittest.mock import patch
K=Path(__file__).resolve().parents[1]
sys.dont_write_bytecode=True
if os.geteuid()==0 or not __debug__:
    raise RuntimeError("Use a non-root disposable Linux test account without -O")
user=pwd.getpwuid(os.getuid()).pw_name
# Claude Code sets CLAUDECODE for its commands; tp then treats them as not typed by the user. This test plays the user.
os.environ.pop('CLAUDECODE',None)


def run(cmd,env=None,cwd=None,check=True,timeout=12):
    r=sp.run([str(x) for x in cmd],cwd=cwd,env=env,stdin=sp.DEVNULL,capture_output=True,timeout=timeout,text=True)
    if check and r.returncode:
        raise Exception(str(cmd[:3])+' exit '+str(r.returncode)+' '+r.stdout[:800]+' '+r.stderr[:800])
    return r


def typed(cmd,env=None,cwd=None):
    """Mode changes need a terminal, as when the user types them."""
    master,slave=pty.openpty()
    try:
        r=sp.run([str(x) for x in cmd],cwd=cwd,env=env,stdin=slave,capture_output=True,timeout=12,text=True)
    finally:
        os.close(slave);os.close(master)
    if r.returncode:
        raise Exception(str(cmd[:3])+' exit '+str(r.returncode)+' '+r.stdout[:800]+' '+r.stderr[:800])
    return r


def load(name,loc):
    s=importlib.util.spec_from_file_location(name,str(K/loc)); mod=importlib.util.module_from_spec(s);s.loader.exec_module(mod);return mod


def capture(fn,*a):
    out=io.StringIO()
    with contextlib.redirect_stdout(out): fn(*a)
    return out.getvalue()


def key(path):
    path.parent.mkdir(parents=True,exist_ok=True)
    run(['ssh-keygen','-q','-t','ed25519','-N','','-C','local-audit','-f',path])
    return ' '.join(Path(str(path)+'.pub').read_text().split()[:2])


def free(ip):
    with socket.socket() as s:
        s.bind((ip,0))
        return s.getsockname()[1]


def stop(p):
    if p.poll() is None:
        os.killpg(p.pid,signal.SIGTERM)
        try:p.wait(2)
        except sp.TimeoutExpired:
            os.killpg(p.pid,signal.SIGKILL);p.wait()
procs=[]


def launch(name,cmd):
    with (W/(name+'.log')).open('a') as log:
        p=sp.Popen([str(x) for x in cmd],stdin=sp.DEVNULL,stdout=log,stderr=log,start_new_session=True)
    procs.append(p)
    time.sleep(.16)
    if p.poll() is not None: raise Exception(name+' not running')
    return p


def verify(title,cond,detail=''):
    if not cond: raise AssertionError('FAILED: '+title+' '+str(detail)[:500])
    print('OK',title,flush=True)


def sshstation(name,ip,port,hostkey,clientpk,dest=None):
    root=W/name;root.mkdir(exist_ok=True)
    cfg=root/'sshd_config'
    lines=[f'ListenAddress {ip}',f'Port {port}',f'HostKey {hostkey}',f'PidFile {root}/pid',f'AllowUsers {user}','PasswordAuthentication no','PubkeyAuthentication yes','KbdInteractiveAuthentication no','UsePAM no','UseDNS no','PrintMotd no','PrintLastLog no','PermitRootLogin no','LogLevel VERBOSE','StrictModes yes']
    if dest:
        relay=root/'relay.conf'
        cfg.write_text('\n'.join(lines+['AuthorizedKeysFile none',f'Include {relay}'])+'\n')
        env={**os.environ,'TP_RELAY_TEST':'1','TP_RELAY_USER':user,'TP_RELAY_KEYDIR':str(root/'tp-relay'),'TP_RELAY_CONF':str(relay),'TP_RELAY_SSHD_CONFIG':str(cfg)}
        script=['sh',roles[name]/'relay/setup-relay.sh']
        for args in [['setup','--from','127.0.0.1',dest], ['add','audit',dest,clientpk],['check']]: run(script+args,env=env)
        r=run(['/usr/sbin/sshd','-T','-f',cfg,'-C','user='+user+',host=local,addr=127.0.0.1'])
        verify(name+' sshd -T, authorized key',all(x in r.stdout.splitlines() for x in ['maxsessions 0','allowtcpforwarding local','permitopen '+dest,'permitlisten none']) and ('permitopen="'+dest+'"') in (root/'tp-relay/authorized_keys').read_text())
    else:
        # Use the same rsync on both sides when it is installed outside /usr/bin.
        executable = shutil.which('rsync')
        if executable and re.fullmatch(r'/[A-Za-z0-9_./-]+', executable):
            lines.append(f'SetEnv PATH={Path(executable).parent}:/usr/bin:/bin')
        ak=root/'authorized_keys';ak.write_text(clientpk)
        params=(roles['gpu']/'container/sshd_config').read_text()
        for k in ('Port','HostKey','PidFile','AuthorizedKeysFile'):
            params=re.sub('(?m)^'+k+' .*$', '',params)
        cfg.write_text('\n'.join(lines+[f'AuthorizedKeysFile {ak}',params])+'\n')
        settings=run(['/usr/sbin/sshd','-T','-f',cfg]).stdout.splitlines()
        expected = ['authorizedkeysfile '+str(ak), 'forcecommand none', 'permittty yes', 'disableforwarding yes']
        verify('interactive endpoint, no forwarding', all(x in settings for x in expected))
    run(['/usr/sbin/sshd','-t','-f',cfg])
    return launch(name,['/usr/sbin/sshd','-D','-e','-f',cfg])


def answered(cmd, answer, env, cwd):
    """The user runs cmd in a terminal (stdin, stdout and stderr) and types answer at the prompt."""
    master, slave = pty.openpty()
    data = b""
    try:
        attrs = termios.tcgetattr(slave)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        os.write(master, (answer + "\n").encode())
        p = sp.Popen([str(x) for x in cmd], cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
                     start_new_session=True)
        try:
            end = time.monotonic() + 30
            while p.poll() is None and time.monotonic() < end:
                if select.select([master], [], [], 0.1)[0]:
                    data += os.read(master, 16384)
            while select.select([master], [], [], 0)[0]:
                data += os.read(master, 16384)
            return p.poll(), data.decode(errors="replace")
        finally:
            stop(p)
    finally:
        os.close(slave)
        os.close(master)


def interactive(tp, env, cwd):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 33, 99, 0, 0))
    before = termios.tcgetattr(slave)
    data = b""
    try:
        p = sp.Popen([tp, "sh"], cwd=cwd, env={**env, "TERM":"dumb"},
                     stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        try:
            end = time.monotonic() + 14
            sent = False
            while p.poll() is None and time.monotonic() < end:
                if select.select([master], [], [], 0.1)[0]:
                    data += os.read(master, 16384)
                if not sent and not termios.tcgetattr(slave)[3] & termios.ICANON:
                    os.write(master, b"test -t 0 && test -t 1 && printf 'TP_%s_OK ' SHELL && stty size\nexit 0\n")
                    sent = True
            while select.select([master], [], [], 0)[0]:
                data += os.read(master, 16384)
            verify("tp sh interactive terminal and size",
                   p.poll() == 0 and b"TP_SHELL_OK 33 99" in data, str(data[-500:]))
            verify("local terminal restored after exit", termios.tcgetattr(slave) == before)
        finally:
            stop(p)
    finally:
        os.close(slave)
        os.close(master)


def test(previous=None):
    global roles
    release=W/'zips'
    run([sys.executable,'-I',K/'build-roles.py','--out',release])
    roles={}
    for path in release.glob('*.zip'):
        role=path.stem.split('-')[1]
        with zipfile.ZipFile(path) as z:
            z.extractall(W/role)
        roles[role]=W/role/'tp-gpu-kit'
    os.environ.update(HOME=str(W/'client'),TP_SETUP_TEST=str(W/'jump-machine'),TP_RELAY_USER=user)
    c=load('jump',roles['jump']/'claude-side.py')
    g=load('gpu',roles['gpu']/'gpu-side.py')
    u=load('user',roles['claude']/'claude-side/install-tp.py')
    os.environ['TP_SETUP_TEST']=str(W/'claude-machine')
    client=load('client',roles['claude']/'claude-side.py')
    if previous:
        data = previous.read_bytes()
        previous_versions = {
            '19d50b843fc7eb399542d769a41fe4b491d7b2161485fd98d1c8906d018d5c9f': 'R2.1.2',
            'd0995a3968c7fdefa8a7695c533978776d1a01a080a73d253e68cdda2943fc77': 'R2.2',
            '5047eb0e823083dc125efd3347ccb25d6c43ce53c77803d837e6064c6cc58596': 'R2.2.1',
            'f46640fe16e0b429ef4d2331bcaf94ef2cc5234b919cce737f9b94f036ae6e6f': 'R2.2.2',
            'a935d818f0775b6fc7719f19d4c0f549c77eba3ff7a2abaaffdf1f3304d0b455': 'R2.2.3',
            # R2.2.4 before tp env: the first release and the one with the clearer preflight messages
            'e6fe0a7650b0a724aa6aed1b350b2ae8a1e9601c670e96096599feaadd2a77ab': 'R2.2.4',
            'f25fd79466cc518d2af7aaaefac3e80ca53755175d7fb1e65002c85718f98a3d': 'R2.2.4',
            # R2.2.4 with tp env (12-18), before the gpu-mode Bash check allowed pipes
            'a59cad617360c657270550809062095d03b7ec449315f22aec7297ccd179b79a': 'R2.2.4',
            # The R2.2.4 tested in a real container (12-18), before the tp run timeout rule was corrected
            '9319a239a8e1e22043006de08c7d81d6d2ae62260da323eb0d593dfbac86f27f': 'R2.2.4',
            # The R2.2.4 with the corrected rule (12-18), before stopping tp env here stopped the container
            '603c195a6d009dcb41d70e96e527f5b4d9590e25e5dee08c01a5442caf144754': 'R2.2.4',
            # The released R2.2.4 (12-18): stopping tp env here stops the container side too
            '822398432c6ada41e9f9413917bb1861f66efcadf5dc13b14c8b15120c5c24c4': 'R2.2.4',
            # The released R2.2.5 (12-22): tp data for data the GPU administrator put into the project
            '4f34f84f853b7154cf44e8115e6b3fbec245afee24cbfe853e4c6fbd733256fa': 'R2.2.5',
        }
        version = previous_versions.get(hashlib.sha256(data).hexdigest())
        if not version:
            raise ValueError("Expected the original R2.1.2, R2.2, R2.2.1, R2.2.2, R2.2.3, R2.2.4 or R2.2.5 tp-claude.zip")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(W/'old')
        old = W/'old/tp-gpu-kit'
        new_client, new_user = client, u
        client = load('legacy_admin', old/'claude-side.py')
        u = load('legacy_user', old/'claude-side/install-tp.py')
    assert c.TEST and client.TEST and not u.SAME_HOME
    verify('release integrity and role isolation',c.verify_release() and client.verify_release() and
                                not hasattr(client,'jump_role') and not hasattr(c,'claude_role'))
    J,S,G,E='127.0.0.2','127.0.0.3','127.0.0.4','127.0.0.5'
    jp,sp1,ep=free(J),free(S),free(E)
    gp=next(x for x in range(2222,2300) if available(G,x) and available("127.0.0.1",22000+x))
    entry=c.ENTRY_OFFSET+gp
    jpkey=key(W/'key-j'); spkey=key(W/'key-s'); epkey=key(W/'key-e')
    usrkey=key(Path(u.KEY));tnpath=W/'jump-machine/etc/tp-tunnel/keys/audit'
    tunkey=key(tnpath)
    t={'switch':S,'port':sp1,'server':G,'hostkey':spkey,'first':2222,'last':2299}
    st={'switch':t,'hop1':J,'hop1_key':jpkey,'hop1_port':jp}
    site=c.site_data(st)
    grant={'name':'audit','user':user,'port':gp,'hostkey':epkey,'tunnel':tunkey,'key':usrkey,'server':G}
    sample={'SWITCH':t,'GRANT':grant,'SITE':site,'USER':dict(name='audit',key=usrkey),'APPLY':dict(name='audit',key=usrkey,tunnel=tunkey),'JUMP':{'from':'127.0.0.1'}}
    def access(p):
        text=capture(c.show_access,'audit',{**grant,'entry':c.ENTRY_OFFSET+p})
        code=re.search('TPGPU1-ACCESS-[A-Z2-7]+-[0-9A-F]{8}',text).group()
        return u.code_decode(code,'ACCESS')[1]
    acc=access(gp)
    sample['ACCESS']=acc
    for kind,d in sample.items():
        code=c.code_encode(kind,d)
        assert u.code_decode(code,kind)[1]==d==g.code_decode(code,kind)[1]
    verify('7 codes: consistency and separation',set(site)=={'hop1','hop1_key','hop1_port','user'} and set(acc)=={'name','key','port','hostkey','user'} and acc['hostkey']==epkey)
    stable=[S,G,spkey.split()[1],tunkey.split()[1],c.fingerprint(spkey),c.fingerprint(tunkey)]
    def clean(text):return not any(s in text for s in stable)
    for p in range(2222,2300):
        a=access(p)
        assert clean(json.dumps([site,a])+u.ssh_conf_text(site,a)) and a['port']==22000+p
    verify('78 ACCESS ports and SSH templates',True)
    for kind,other in [('SITE','SWITCH'),('ACCESS','GRANT')]:
        try: u.code_decode(c.code_encode(other,sample[other]),kind)
        except u.CodeError:pass
        else:raise Exception('unexpected code accepted')
    verify('wrong code types rejected',True)
    etc=tnpath.parent.parent
    (etc/'ssh_config').write_text(c.tunnel_conf_text(t))
    (etc/'known_hosts').write_text('tp-switch '+spkey+'\n')
    fwd=c.tunnel_env_text('audit',entry,t,gp).split('TP_FORWARD=')[1].strip()
    jump=sshstation('jump',J,jp,W/'key-j',usrkey,f'127.0.0.1:{entry}')
    switch=sshstation('switch',S,sp1,W/'key-s',tunkey,f'{G}:{gp}')
    auth=g.key_line({'name':'audit','key':usrkey,'active':True})
    end=sshstation('endpoint',E,ep,W/'key-e',auth)
    proxy=launch('proxy',['/usr/bin/systemd-socket-activate','-l',f'{G}:{gp}','/usr/lib/systemd/systemd-socket-proxyd',f'{E}:{ep}'])
    tunnel=launch('tunnel',['ssh','-F',etc/'ssh_config','-i',tnpath,'-N','-L',fwd,'tp-switch'])
    for _ in range(50):
        if not available('127.0.0.1',entry):break
        time.sleep(.05)
    def invoke(mod,fn,inputs):
        buf=io.StringIO()
        with patch('builtins.input',side_effect=inputs),contextlib.redirect_stdout(buf):
            status=fn()
        if status:print(buf.getvalue()[-700:])
        verify('installer returned success',status==0 and clean(buf.getvalue()))
        return buf.getvalue()
    (W/'claude-machine/var/log').mkdir(parents=True)
    with (contextlib.nullcontext() if shutil.which('rsync') else patch.object(client,'cl_tools',lambda st:None)):
        invoke(client,lambda:client.main(['claude-side.py','claude']),[c.code_encode('SITE',site),'q'])
    u.HERE=str(W/'claude-machine/opt/tp-gpu')
    files = ['install-tp.py','site.code','tp','tp-env.py','tp-mode.py']
    first = files
    if previous:
        # R2.1.2 had no tp-mode.py; tp-env.py came with the 12-18 R2.2.4.
        first = [x for x in files if not (x == 'tp-mode.py' and version == 'R2.1.2')
                 and not (x == 'tp-env.py' and not (old/'claude-side/tp-env.py').is_file())]
    verify('installed files match role', sorted(x.name for x in Path(u.HERE).iterdir()) == first)
    Path(u.CLAUDE_MD).parent.mkdir(exist_ok=True)
    Path(u.CLAUDE_MD).write_text('UNRELATED_USER_TEXT\n')
    u.save_state(dict(name='audit',profile=u.CODE_VER))
    with (contextlib.nullcontext() if shutil.which('rsync') else patch.object(u,'check_tools',lambda:None)):
        invoke(u,lambda:u.main(['install-tp.py']),[c.code_encode('ACCESS',acc)])
    if previous:
        key_before, state_before = Path(u.KEY).read_bytes(), u.load_state()
        settings = Path(u.HOME)/'.claude/settings.json'
        custom = {"hooks":[{"type":"command","command":"echo existing"}]}
        perms = {"allow":["Bash(tp info)"]}
        existing = json.loads(settings.read_text()) if settings.exists() else {}
        existing.setdefault('hooks', {}).setdefault('SessionStart', []).insert(0,custom)
        existing['permissions'] = perms
        settings.write_text(json.dumps(existing))
        if version != 'R2.1.2':
            mode_dir = Path(u.HOME)/'mode-test'
            mode_dir.mkdir()
            typed([Path(u.BIN_DIR)/'tp','mode','local'],cwd=mode_dir)
            if version not in ('R2.2.4', 'R2.2.5'):
                auto_dir = Path(u.HOME)/'auto-test'   # R2.2 to R2.2.3 still had auto
                auto_dir.mkdir()
                typed([Path(u.BIN_DIR)/'tp','mode','auto'],cwd=auto_dir)
        os.close(client._LOCK)  # equivalent to the old administrator CLI exiting
        new_user.HERE = u.HERE
        client, u = new_client, new_user
        invoke(client,lambda:client.main(['claude-side.py','claude']),['2','q'])
        verify('admin menu 2 updates Claude files', sorted(x.name for x in Path(u.HERE).iterdir()) == files)
    with (contextlib.nullcontext() if shutil.which('rsync') else patch.object(u,'check_tools',lambda:None)):
        upgrade_text = invoke(u,lambda:u.main(['install-tp.py']),[])
        verify('installer says auto is gone', '取消了 auto' in upgrade_text)
        verify('tp env helper installed', (Path(u.BIN_DIR)/'tp-env.py').is_file())
        # An upgrade from an older R2.2.4 must replace the Hook and the CLAUDE.md rules, not just keep the files.
        verify('installed tools and rules are this release',
               all((Path(u.BIN_DIR)/x).read_bytes() == (Path(u.HERE)/x).read_bytes() for x in ('tp', 'tp-mode.py', 'tp-env.py'))
               and u.CLAUDE_BLOCK in Path(u.CLAUDE_MD).read_text())
        if previous:
            if version != 'R2.1.2':
                verify('user project mode retained', '目前模式：local' in run([Path(u.BIN_DIR)/'tp','mode','show'],cwd=mode_dir).stdout)
                if version not in ('R2.2.4', 'R2.2.5'):
                    verify('saved auto reads as gpu', '目前模式：gpu' in run([Path(u.BIN_DIR)/'tp','mode','show'],cwd=auto_dir).stdout)
                # R2.2 and R2.2.1 only get the file-tool group (new in R2.2.2). Existing groups stay as they were.
                expected = json.loads(json.dumps(existing))
                if version in ('R2.2', 'R2.2.1'):
                    expected['hooks']['PreToolUse'].append({"matcher":"Edit|Write|MultiEdit|NotebookEdit",
                                                            "hooks":[{"type":"command","command":u.HOOK_COMMAND}]})
                    verify('only the file-tool hook added on upgrade', json.loads(settings.read_text()) == expected)
                else:
                    verify('settings unchanged on upgrade', json.loads(settings.read_text()) == expected)
            verify('key and access retained', key_before == Path(u.KEY).read_bytes() and state_before == u.load_state())
            cfg = json.loads(settings.read_text())
            verify('hooks and permissions retained', cfg['hooks']['SessionStart'][0] == custom and cfg['permissions'] == perms)
            invoke(u,lambda:u.main(['install-tp.py']),[])
            verify('repeat user setup after upgrade', json.loads(settings.read_text()) == cfg)
    verify('user content retained, no new history copies',Path(u.CLAUDE_MD).read_text().startswith('UNRELATED_USER_TEXT\n') and not list((W/'client').rglob('*.bak*')))
    sshbase=['ssh','-F',u.CONF,'-o','ControlMaster=no','-o','ControlPath=none']
    for alias,h,pt in [('tp-hop1',J,jp),('tp-gpu','127.0.0.1',entry)]:
        r=run(sshbase+['-G',alias])
        verify('ssh -G '+alias,clean(r.stdout) and ('hostname '+h) in r.stdout.splitlines() and 'port '+str(pt) in r.stdout.splitlines() and (alias!='tp-gpu' or 'proxyjump tp-hop1' in r.stdout.splitlines()))
    verify('generated client files exclude backend identities',all(clean(x.read_text()) for tree in [W/'client',W/'claude-machine'] for x in tree.rglob('*') if x.is_file() and not x.is_socket()))
    result=run(sshbase+['-vvv','tp-gpu','true'],check=False)
    verify('sshd relays + independent tunnel + socket-proxyd + endpoint',result.returncode==0 and clean(result.stdout+result.stderr))
    rt=run(sshbase+['tp-hop1','true'],check=False)
    verify('relay denies session',rt.returncode!=0 and 'no more sessions' in (W/'jump.log').read_text())
    oldkn=Path(u.KNOWN).read_text()
    badkey=key(W/'unrelated-key')
    Path(u.KNOWN).write_text(oldkn.replace(epkey,badkey))
    change=run(sshbase+['tp-gpu','true'],check=False)
    verify('changed host key rejected',change.returncode!=0 and 'Host key verification failed' in change.stderr and clean(change.stderr))
    Path(u.KNOWN).write_text(oldkn)
    local=W/'client/lab';local.mkdir()
    tp=Path(u.BIN_DIR)/'tp'
    remote=W/'endpoint/space/lab'; (remote/'.tp/logs').mkdir(parents=True)
    (remote/'.tp/origin').write_text(str(local)+'\n')
    tag='LAB_COMMAND_OUTPUT'
    (remote/'fixture.txt').write_text(tag+'\n')
    (remote/'.tp/logs/audit.log').write_text(tag+'\n')
    env={**os.environ,'TP_SSH':' '.join(sshbase),'TP_BASE':str(remote.parent)}
    shown=run([tp,'mode','show'], env=env,cwd=local).stdout
    verify('default gpu', '目前模式：gpu' in shown and '尚未設定' in shown)
    refused=run([tp,'mode','local'],env=env,cwd=local,check=False)
    verify('mode change needs a terminal', refused.returncode==2 and '尚未設定' in run([tp,'mode','show'],env=env,cwd=local).stdout)
    typed([tp,'mode','local'],env=env,cwd=local)
    refused=run([tp,'sh','cat fixture.txt'],env=env,cwd=local,check=False)
    verify('local refuses even with a working channel', refused.returncode==2 and tag not in refused.stdout and 'local' in refused.stderr)
    typed([tp,'mode','gpu'],env=env,cwd=local)
    verify('gpu uses the live endpoint', tag in run([tp,'sh','cat fixture.txt'],env=env,cwd=local).stdout)
    status,text=answered([tp,'mode','auto'],'',env,local)
    verify('auto removed', status==2 and '取消了 auto' in text and '目前模式：gpu' in run([tp,'mode','show'],env=env,cwd=local).stdout)
    for args in [['sh','cat fixture.txt'],['log','audit'],['sh','cat fixture.txt 1>&2']]:
        z=run([tp,*args],env=env,cwd=local)
        verify('tp '+args[0],tag in z.stdout+z.stderr)
    interactive(tp, env, local)
    arbitrary = run([tp, 'sh', """python3 -c 'print(7 * 9)'"""], env=env, cwd=local)
    verify("user Python command", arbitrary.stdout.strip() == "63")
    failure = run([tp, 'sh', 'exit 7'], env=env, cwd=local, check=False)
    verify("program exit status", failure.returncode == 7)
    (remote/'data'/'approved-v1').mkdir(parents=True)
    (remote/'data'/'approved-v1'/'rows.csv').write_text('1,2,3\n')
    found=run([tp,'data','approved-v1'],env=env,cwd=local).stdout
    verify('tp data finds a project dataset',str(remote/'data'/'approved-v1') in found)
    verify('tp data counts its files over SSH', '1 個檔案' in found and '（6 bytes）' in found, found)
    verify('missing dataset does not imply missing backup', '備份' in run([tp,'data','not-in-container'],env=env,cwd=local).stdout)
    checked=run([tp,'data','--verify','not-in-container'],env=env,cwd=local,check=False)
    verify('tp data --verify refuses a dataset it cannot read', checked.returncode==2 and '沒有可讀的 /data/not-in-container' in checked.stderr, checked)
    # This proves actual bytes can travel over SFTP. Test rsync independently below.
    payload = local / 'sample.bin'
    payload.write_bytes(bytes(range(256)) * 32)
    result = local / 'returned.bin'
    staged = remote / 'temporary.bin'
    batch = W / 'sftp-batch'
    batch.write_text(f'put "{payload}" "{staged}"\nget "{staged}" "{result}"\n')
    run(['sftp', '-b', batch, '-F', u.CONF, '-o', 'ControlMaster=no', '-o', 'ControlPath=none', 'tp-gpu'])
    verify('direct SFTP upload and download', payload.read_bytes() == staged.read_bytes() == result.read_bytes())
    # Real tp dispatch and SSH on both paths. A no-copy test double is only used
    # for runs with files already present when this test host has no rsync.
    if not shutil.which('rsync'):
        print('SKIP rsync data transfer: no rsync. Use already staged files for run, bg and wait.')
        bindir=W/'bin';bindir.mkdir()
        stub=bindir/'rsync'
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$TP_LAB_ARGS"\n'
                        'case " $* " in *" --stats "*) echo "Total transferred file size: 0 bytes";; esac\n')
        stub.chmod(0o700)
        env['PATH']=str(bindir)+os.pathsep+env['PATH']
        args_file = W / "rsync-args"
        env["TP_LAB_ARGS"] = str(args_file)
        def record(*tokens):
            args_file.unlink(missing_ok=True)
            run([tp, *tokens], env=env, cwd=local)
            values = args_file.read_text().splitlines()
            assert values[values.index("-e")+1] == env["TP_SSH"]
            return values
        args = record("sync")
        verify("sync arguments and exclusions only",
               args[-1] == "tp-gpu:" + str(remote) + "/" and
               {"--exclude=.env", "--exclude=.ssh", "--exclude=/.tp"} <= set(args))
        args = record("push", "sample.bin")
        verify("push arguments only", args[-2] == str(payload) and args[-1].startswith("tp-gpu:"))
        (remote/"outputs").mkdir()
        (remote/"outputs/report.txt").write_text("RESULT-OK")
        args = record("pull", "outputs/report.txt")
        verify("pull arguments and exclusions only",
               args[-2].startswith("tp-gpu:") and "--safe-links" in args and "--exclude=.claude" in args)
    else:
        (local/'input.txt').write_text('DATA-OK')
        (local/'.env').write_text('LOCAL-ONLY')
        run([tp,'sync'],env=env,cwd=local)
        verify('actual sync and exclusions',(remote/'input.txt').read_text()=='DATA-OK' and not (remote/'.env').exists())
        (local/"data").mkdir()
        (local/"data"/"item").write_text("PUSH-OK")
        run([tp,"push","data"],env=env,cwd=local)
        verify("actual push",(remote/"data/item").read_text()=="PUSH-OK")
        # No upload size limit: 1 GiB goes through as Claude Code would run it (no terminal, no question).
        with (local/"data"/"oversize").open("wb") as fd:
            fd.truncate(1024**3)
        # About 11 s on an idle 8-core server: the default 12 s of run() fails as soon as the machine is busy.
        sent=run([tp,"push","data"],env={**env,'CLAUDECODE':'1'},cwd=local,timeout=120)
        verify("1 GiB push over SSH without a limit or a question", (remote/"data/oversize").stat().st_size == 1024**3
               and '選項' not in sent.stderr and 'xfr#' not in sent.stdout)
        checked=run([tp,"push","--check","data"],env=env,cwd=local)
        verify("push --check after the upload", '本次待傳 0 bytes' in checked.stdout)
        # In the user's terminal, tp push shows rsync's overall progress.
        (local/"data"/"later").write_text("LATER-OK")
        code, shown = answered([tp,"push","data"], "", env, local)
        verify("progress in a terminal", code == 0 and 'xfr#' in shown and
               (remote/"data/later").read_text() == "LATER-OK", shown[-600:])
        (remote/"data/oversize").unlink()
        # data/ is excluded by default. An ordinary project run still works.
        (remote/'outputs').mkdir()
        (remote/'outputs/report.txt').write_text('RESULT-OK')
        run([tp,'pull','outputs/report.txt'],env=env,cwd=local)
        verify('actual pull',(local/'outputs/report.txt').read_text()=='RESULT-OK')
    r=run([tp,'run','printf FOREGROUND'],env=env,cwd=local)
    verify('foreground execution','FOREGROUND' in r.stdout)
    sample = run([tp,'run',"""python3 -c 'print(sum([1., 1., 1., 1.]))'"""],env=env,cwd=local)
    verify("tp run with nested quotes (CPU only)", "4.0" in sample.stdout)
    run([tp,'bg','smoke','printf BACKGROUND'],env=env,cwd=local)
    r=run([tp,'wait','smoke','1'],env=env,cwd=local)
    verify('background completion','BACKGROUND' in r.stdout)
    r=run([tp,'ps'],env=env,cwd=local)
    verify('resource summary','GPU' in r.stdout)
    # tp env end to end: the installed tp-env.py, the real SSH chain and the endpoint's Python.
    # apt.txt asks for the base-files version already installed, so nothing is downloaded or sent.
    installed = sp.run(['dpkg-query','-W','-f=${Version}','base-files'],stdout=sp.PIPE,
                       stderr=sp.DEVNULL,text=True) if shutil.which('dpkg-query') and shutil.which('apt-get') else None
    if installed and installed.returncode == 0 and installed.stdout:
        envenv = {**env,'TP_ENV_PYTHON':sys.executable,'XDG_CACHE_HOME':str(W/'client/.cache')}
        def files(p): return [x for x in p.rglob('*') if x.is_file()]
        (local/'apt.txt').write_text(f'base-files={installed.stdout}\n')
        made = run([tp,'env'],env=envenv,cwd=local,timeout=120)
        lock = json.loads((local/'tp-env.lock').read_text())
        verify('tp env over SSH needs no download', lock['apt'] == lock['pip'] == [] and '套件環境已就緒' in made.stdout
               and not files(W/'client/.cache/tp') and not files(remote.parent/'.tp-cache'), made)
        used = run([tp,'run','echo "$TP_ENV"'],env=envenv,cwd=local).stdout.strip()
        eid = load('installed_tp_env', Path(u.BIN_DIR)/'tp-env.py').env_id(lock)
        verify('tp run uses the environment', used == f"{remote}/.tp/env/{eid}", used)
        # tp env stopped here (Ctrl-C, a stopped task) while the project's check runs and prints nothing: sshd closes
        # the endpoint side's output and it stops too. The check ends; the environment and tp-env.lock stay as they were.
        def alive(pid):
            try: return Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[0] != 'Z'
            except OSError: return False
        mark, before = W/'client/check.pid', (local/'tp-env.lock').read_bytes()
        (local/'tp-env-check.sh').write_text(f'echo $$ > {mark}\nexec sleep 300\n')
        p = sp.Popen([str(tp),'env'],env=envenv,cwd=local,stdin=sp.DEVNULL,stdout=sp.PIPE,stderr=sp.STDOUT,text=True,
                     start_new_session=True)
        try:
            deadline = time.monotonic()+120     # not end: that is the endpoint's sshd, stopped further down
            while not (mark.exists() and mark.read_text().strip()) and p.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            check = int(mark.read_text()) if mark.exists() and mark.read_text().strip() else 0
            os.killpg(p.pid, signal.SIGTERM)
            shown = p.communicate(timeout=60)[0]
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL); p.wait()
        deadline = time.monotonic()+15
        while check and alive(check) and time.monotonic() < deadline:
            time.sleep(0.1)
        envs = sorted(x.name for x in (remote/'.tp/env').iterdir() if re.fullmatch('[0-9a-f]{16}', x.name))
        verify('stopping tp env here ends the check behind sshd', check and not alive(check) and envs == [eid]
               and (local/'tp-env.lock').read_bytes() == before and not (remote/'.tp/env'/eid/'.check').exists(), shown)
        (local/'tp-env-check.sh').unlink()
        used = run([tp,'run','echo "$TP_ENV"'],env=envenv,cwd=local).stdout.strip()
        verify('tp run still uses the environment', used == f"{remote}/.tp/env/{eid}", used)
        (local/'apt.txt').write_text(f'# changed\nbase-files={installed.stdout}\n')
        stale = run([tp,'run','true'],env=envenv,cwd=local,check=False)
        verify('changed apt.txt stops tp run', stale.returncode == 3 and '先執行 tp env' in stale.stderr, stale)
        (local/'apt.txt').unlink()
        run([tp,'env'],env=envenv,cwd=local,timeout=120)
        plain = run([tp,'run','echo "[$TP_ENV]"'],env=envenv,cwd=local).stdout.strip()
        verify('without the lists tp env removes the lock', not (local/'tp-env.lock').exists() and plain == '[]', plain)
    else:
        print('SKIP tp env: no dpkg-query, apt-get or base-files')
    run([tp,'down'],cwd=local,check=False)
    try:
        with socket.socket(socket.AF_UNIX):pass
    except PermissionError:
        print('SKIP SSH multiplexing: AF_UNIX unavailable. Test-only config uses ControlPath none.')
        conf=Path(u.CONF)
        conf.write_text(re.sub(r"(?m)^  ControlPath .*$","  ControlPath none",conf.read_text().replace("ControlMaster auto","ControlMaster no")))
    verify('dedicated SSH config' ,tag in run([tp,'sh','cat fixture.txt'],env={**os.environ,'TP_BASE':str(remote.parent)},cwd=local).stdout)
    run([tp,'down'],cwd=local,check=False)
    for label,pr in [('backend stopped',end),('jump entry stopped',tunnel)]:
        stop(pr)
        out=capture(u.connection_test,site,acc)
        verify(label+' installer failure',clean(out) and ('✗' in out or '無法連線' in out))
        r=run([tp,'up'],cwd=local,check=False)
        verify(label+' tp up',r.returncode!=0 and clean(r.stderr+r.stdout))
    with contextlib.redirect_stdout(io.StringIO()):
        assert u.main(['install-tp.py','--remove','--yes'])==0
    verify('removal keeps personal text',not tp.exists() and not (Path(u.BIN_DIR)/'tp-env.py').exists()
           and 'UNRELATED_USER_TEXT' in Path(u.CLAUDE_MD).read_text())


def available(ip,port):
    try:
        with socket.socket() as s:s.bind((ip,port))
        return True
    except OSError:return False


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upgrade-from',type=Path,help='R2.1.2, R2.2, R2.2.1, R2.2.2, R2.2.3 or R2.2.4 tp-claude.zip for an upgrade rehearsal')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='tp-lab-', dir=Path.home()) as name,patch.dict(os.environ,{}):
        W=Path(name)
        try:test(args.upgrade_from)
        except Exception:
            for f in W.glob('*.log'): print(f.name, f.read_text()[-420:])
            raise
        finally:
            for p in reversed(procs):stop(p)
            procs.clear()
