from __future__ import annotations
import json, os, pathlib, re, shutil, sqlite3, time, uuid
from accounts import identity, protected_json, read_goal, transfer_goal, codex_binary, inherit_project_trust, database_connection, plain_path, codex_state_home, LOCALDATA, load_json, atomic_json
from local_rpc import OrcaRpc, RpcError
from windows_shutdown import find_shutdown_process, shutdown_process_exited, terminate_shutdown_process
from transcript import read_transcript, resume_arguments, permission_policy_equal, powershell_quote
from recovery_policy import proxy_session, recovery_error

ORCA_STARTUP_PHASES = (
    'resume-process', 'resume-process-created', 'verify-account', 'verify-account-intent',
    'verify-account-sent', 'orca-destination-verified', 'send-continuation', 'continuation-accepted',
)
STALE_PANE_ERRORS = ('terminal_handle_stale', 'terminal_not_found', 'pty_incarnation_mismatch')

class OrcaHandoffPending(RuntimeError):
    pass


class OrcaHandoffSuperseded(RuntimeError):
    pass


class OrcaExitUnverified(OrcaHandoffPending):
    pass


def write_accepted(result):
    send = result.get('send') or result
    settlement = send.get('writeSettlement')
    return send.get('accepted') is True and (settlement is None or
        isinstance(settlement, dict) and settlement.get('outcome') == 'accepted')

def goal_progress_preserved(before, after):
    if before is None or after is None:return before is None and after is None
    return bool(before.get('goal_id') and
        all(before.get(k)==after.get(k) for k in ('goal_id','objective','token_budget','created_at_ms')) and
        all(isinstance(before.get(k),(int,float)) and isinstance(after.get(k),(int,float))
            and after[k]>=before[k] for k in ('tokens_used','time_used_seconds')))


def goal_owner_preserved(before, after):
    if before is None or after is None:return before is None and after is None
    return bool(before.get('goal_id') and
        all(before.get(k)==after.get(k) for k in ('goal_id','objective','token_budget','created_at_ms'))
        and all(isinstance(before.get(k),(int,float)) and isinstance(after.get(k),(int,float))
            and after[k]>=before[k] for k in ('tokens_used','time_used_seconds')))


def goal_completed_by_resumed_turn(before, after, turn):
    if not goal_progress_preserved(before,after) or after.get('status')!='complete':return False
    started=turn.get('_turn_started_at_ms')
    updated=after.get('updated_at_ms')
    if not isinstance(started,(int,float)) or not isinstance(updated,(int,float)) or updated<started:return False
    return any(after.get(k,0)>before.get(k,0) for k in ('tokens_used','time_used_seconds'))


def owned_goal_pause(expected, actual):
    return bool(expected and actual and actual.get('status')=='paused'
        and actual.get('updated_at_ms')==expected.get('updated_at_ms')
        and goal_progress_preserved(expected,actual))

def exited_pane(wait, terminal):
    return (isinstance(wait,dict) and wait.get('handle')==terminal and wait.get('condition')=='exit'
        and wait.get('satisfied') is True and wait.get('status')=='exited')

def screen_quota(info, screen, *, verified_at=None):
    if info.get('status')=='failed' and recovery_error(info.get('error_kind')):
        return
    text='\n'.join(screen.get('tail',[])).lower()
    matches=list(re.finditer(r"you(?:'|\u2019)?ve hit your usage limit|you have hit your usage limit|usage limit reached",text))
    started=info.get('_turn_started_at_ms')
    observed=info.get('agent_updated_at')
    working_hook=(info.get('agent_state') in ('working','running') and isinstance(started,(int,float))
        and isinstance(observed,(int,float)) and observed>=started)
    turn=info.get('turn_id')
    if (info.get('status')=='running' and turn and info.get('_started_turn_id')==turn
            and info.get('_context_turn_id')==turn and isinstance(verified_at,(int,float))
            and isinstance(started,(int,float)) and started>=verified_at*1000
            and (working_hook or not idle_tui(screen))):
        # The replacement pane can still display the old login's quota banner
        # underneath an active native turn.
        return
    if (screen.get('source')=='screen' and info.get('status')!='interrupted' and info.get('turn_id')
            and matches and matches[-1].start()>text.rfind('worked for ')):
        info.update(status='failed',error_kind='quota',_screen_quota=True)

def idle_tui(screen):
    text='\n'.join(screen.get('tail',[]))
    return bool(screen.get('source')=='screen' and not screen.get('draft')
        and re.search(r'^\s*[\u203a>]\s*(?:Ask Codex\b|$)',text,re.M)
        and not re.search(r'^[^A-Za-z0-9\n]*Working\s*\(',text,re.M))

def quota_reminder(screen):
    text='\n'.join(screen.get('tail',[]))
    return all(marker in text for marker in ('Approaching rate limits','Keep current model','esc back'))


def selected_goal_resume_menu(screen, objective):
    if screen.get('source')!='screen' or screen.get('draft') or not isinstance(objective,str):
        return False
    rows=screen.get('tail',[])
    title='Resume paused goal?'
    for index, row in enumerate(rows):
        if not row.rstrip().endswith(title):
            continue
        column=len(row.rstrip())-len(title)
        # The centered menu overlays the transcript instead of clearing
        # the whole terminal. Its focus marker can sit left of the title.
        menu_rows=[]
        for line in rows[index:index+32]:
            text=line[column:]
            marker=re.search(r'[>›❯]\s{0,2}$',line[max(0,column-3):column])
            if marker and re.match(r'\s*[12]\.',text):
                text=marker.group()+text
            menu_rows.append(text)
        menu=re.match(r'Resume paused goal\?\s*\n\s*Goal:\s*(.*?)\n'
            r'\s*[>›❯]\s*1\.\s+Resume goal\s+Mark it active and continue when idle\s*\n'
            r'\s*2\.\s+Leave paused[^\n]*\n\s*enter select\s*[·•]\s*esc back',
            '\n'.join(menu_rows),re.DOTALL|re.IGNORECASE)
        if menu and objective.split() and menu.group(1).split()==objective.split():
            return True
    return False

def shell_exit_confirmed(screen, sid, process=None, terminal=None, incarnation=None, *, agent_running=None):
    text = '\n'.join(screen.get('tail', []))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    identifier = r'\s*'.join(re.escape(c) for c in sid)
    exit_hint = bool(re.search(r'(?:\bcodex\s+resume\s+|^Session ID:\s*)' +
        identifier + r'(?=\s|$)', text, re.M))
    if screen.get('source') != 'screen' or not exit_hint or not lines:return False
    prompt_proof = bool(re.fullmatch(r'PS .+>\s*', lines[-1])) and not screen.get('draft')
    if process is None:return prompt_proof
    foreground=process.get('foregroundProcess')
    name=foreground.strip().strip('"\'').replace('\\','/').rsplit('/',1)[-1].lower() if isinstance(foreground,str) else ''
    shell_foreground=name in ('powershell','powershell.exe','pwsh','pwsh.exe')
    if process.get('childProcessEvidence')=='children':
        # Other background children can outlive the old foreground Codex.
        return prompt_proof and shell_foreground and agent_running is False
    if process.get('verdict') == 'unverifiable':return prompt_proof
    evidence = process.get('foregroundProcessEvidence')
    if evidence is not None:
        if isinstance(evidence,dict) and evidence.get('verdict') == 'unverifiable':return prompt_proof
        if (not isinstance(evidence,dict) or evidence.get('verdict') != 'live'
                or evidence.get('ptyId') != terminal or evidence.get('ptyIncarnationId') != incarnation
                or not isinstance(evidence.get('capturedAgeMs'),(int,float))
                or not 0 <= evidence['capturedAgeMs'] <= 2000):return False
    if process.get('hasChildProcesses') is not False:return False
    return shell_foreground and not screen.get('draft')


def quit_footer_visible(screen, sid):
    if screen.get('source')!='screen' or screen.get('draft'):
        return False
    lines=[row.strip() for row in screen.get('tail',[]) if row.strip()]
    if len(lines)<4:
        return False
    # Require the exit footer at the bottom, after the most recent command.
    footer=lines[-4:]
    return (footer[0].startswith('Token usage:') and footer[1]=='To continue this session, run:'
        and footer[2].casefold()==f'codex resume {sid}'.casefold()
        and footer[3].startswith('Or run codex resume and select '))


def rendered_resume_echo(screen, sid):
    rows=[row.strip() for row in screen.get('tail',[]) if row.strip()]
    if not rows or not quit_footer_visible(dict(screen,tail=rows[:-1]),sid):return None
    match=re.fullmatch(r'(PS .+>)\s+codex resume',rows[-1],re.I)
    return match.group(1) if match else None


class OrcaAdapter:
    def __init__(self, accounts, rpc=None):
        self.accounts = accounts
        self.rpc = rpc or accounts.rpc or OrcaRpc()
        try: self.bindings = load_json(LOCALDATA / 'orca-bindings.json')
        except (OSError, ValueError): self.bindings = {}
        self._catalog_cache = []
        self._catalog_checked = 0
        self.live_panes = None

    def selectable_sessions(self, live_rows):
        # Saved history is display-only. Recovery still requires a verified live
        # owner from discover(), so selecting an old chat cannot launch a copy.
        if time.time()-self._catalog_checked>=30:
            homes={str(r['orca_home']) for r in getattr(self.accounts,'records',[]) if r.get('orca_home')}
            homes.update(s['home'] for s in live_rows if s.get('home'))
            saved={}
            for home in homes:
                path=codex_state_home(home)/'state_5.sqlite'
                if not path.is_file():continue
                try:
                    with database_connection(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=1) as conn:
                        conn.row_factory=sqlite3.Row
                        columns={r[1] for r in conn.execute('PRAGMA table_info(threads)')}
                        if 'id' not in columns:continue
                        fields=[k for k in ('id','title','updated_at','updated_at_ms','archived','is_archived','source','agent_path') if k in columns]
                        for raw in conn.execute('SELECT '+','.join('"'+k+'"' for k in fields)+' FROM threads LIMIT 5000'):
                            row=dict(raw)
                            if row.get('archived') or row.get('is_archived') or row.get('agent_path') not in (None,'','/root'):continue
                            try:source=json.loads(row.get('source') or '{}')
                            except (ValueError,TypeError):source={}
                            if isinstance(source,dict) and 'subagent' in source:continue
                            sid=row['id']
                            try:uuid.UUID(sid)
                            except (ValueError,TypeError,AttributeError):continue
                            updated=row.get('updated_at_ms') or (row.get('updated_at') or 0)*1000
                            if sid not in saved or updated>saved[sid]['updated_at']:
                                saved[sid]={'id':sid,'title':row.get('title') or 'Orca conversation',
                                    'status':'Open in Orca','goal_status':None,'attached':False,'updated_at':updated}
                except (OSError,sqlite3.Error):continue
            self._catalog_cache=list(saved.values());self._catalog_checked=time.time()
        rows={r['id']:dict(r) for r in self._catalog_cache}
        for row in live_rows:
            rows[row['id']]={k:row.get(k) for k in ('id','title','status','goal_status')} | {
                'attached':row.get('supported') is not False,'updated_at':time.time()*1000}
        return sorted(rows.values(),key=lambda r:(r['attached'],r['updated_at']),reverse=True)

    def discover(self):
        self.live_panes = None
        try:
            snapshots = self.rpc.call('session.tabs.listAll')['snapshots']
            terminals = self.rpc.call('terminal.list', {'includeVisualLayouts': False, 'requireFreshPtyLiveness': True})['terminals']
        except RpcError as exc:
            # Codex monitoring must not require an open Orca window. A live or
            # uncertain Orca process still needs an ownership check before sharing.
            if exc.code == 'unavailable' and self.rpc.application_running() is False:
                return []
            raise
        by_pty = {t.get('ptyId'): t for t in terminals}
        found = []
        for snapshot in snapshots:
            for tab in snapshot.get('tabs', []):
                agent = tab.get('agentStatus') or {}
                if agent.get('agentType') != 'codex': continue
                provider = agent.get('providerSession') or {}
                path = provider.get('transcriptPath')
                if not path or not provider.get('id'): continue
                path = str(plain_path(path))
                try:
                    info = read_transcript(path)
                    if info['id'] != provider['id']: continue
                    # A recorded managed home must actually contain this transcript.
                    home = next(p for p in pathlib.Path(path).parents if (p / 'auth.json').exists())
                    account = identity(protected_json(home / 'auth.json'))
                    goal = read_goal(home, info['id'])
                except (OSError, ValueError, StopIteration): continue
                terminal = by_pty.get(tab.get('ptyId')) or {}
                state = agent.get('state')
                screen={}
                if terminal.get('handle') and state in ('working','running','idle','done','error'):
                    try:
                        screen=self.rpc.call('terminal.read', {'terminal':terminal['handle'],
                            'expectedIncarnationId':terminal.get('incarnationId'),'screen':True,'limit':2500})['terminal']
                    except RpcError as exc:
                        if exc.code not in STALE_PANE_ERRORS:raise
                        continue  # A stale tab cannot attest to live ownership.
                waiting = state in ('waiting', 'permission', 'asking', 'approval', 'needs-input')
                if state in ('working', 'running') and info['status'] not in ('interrupted','failed'): info['status'] = 'running'
                if state in ('idle', 'done') and info['status'] == 'running': info['status'] = 'idle'
                info.update(app='orca', title=tab.get('title') or 'Codex chat', provider='codex',
                    account_key=account['key'] if account else None, home=str(home),
                    goal_status=goal.get('status') if goal else None, waiting=waiting,
                    worktree=snapshot['worktree'], tab_id=terminal.get('tabId') or tab['id'], leaf_id=tab.get('leafId'),
                    pty_id=tab.get('ptyId'), terminal=terminal.get('handle'), incarnation=terminal.get('incarnationId'),
                    connected=bool(terminal.get('connected')), supported=bool(terminal.get('handle')),
                    agent_state=state, agent_updated_at=agent.get('updatedAt'),
                    _goal=goal)
                found.append(info)
                binding = self.bindings.get(info['id'])
                verified_at=None
                if binding and binding.get('terminal') == info['terminal'] and binding.get('incarnation') == info['incarnation']:
                    current_identity = identity(protected_json(pathlib.Path(binding['home']) / 'auth.json'))
                    actual = read_transcript(binding['path'])
                    timestamp = info.get('agent_updated_at') or 0
                    try:source_alias=os.path.samefile(info['path'],binding['path'])
                    except OSError:source_alias=False
                    if current_identity and current_identity['key'] == binding['key'] and actual['id'] == info['id'] and (info['account_key']==binding['key'] or source_alias):
                        # The managed pane may retain its original provider path.
                        # A verified launch plus the exact same physical transcript
                        # binds that stale path to the explicitly attested home.
                        info.update(home=binding['home'],path=binding['path'],account_key=binding['key'])
                        for key in ('status','error_kind','turn_id','event_pos','model','effort','model_provider',
                                'approval_policy','sandbox_policy','permission_profile',
                                'active_permission_profile','_context_turn_id','_started_turn_id','_turn_started_at_ms'):
                            if key in actual:info[key]=actual[key]
                        if actual['status']!='failed':info.pop('_screen_quota',None)
                        bound_goal = read_goal(binding['home'], info['id'])
                        info['goal_status'] = bound_goal.get('status') if bound_goal else None
                        info['_goal'] = bound_goal
                        verified_at=binding.get('verified_at')
                    elif info['account_key'] != binding['key']:
                        if time.time()-binding.get('verified_at',0)<60:
                            info.update(status='unknown',reserved_keys=[info['account_key'],binding['key']])
                        else:self.bindings.pop(info['id'], None)
                # Resolve the managed transcript before applying supplemental
                # screen evidence; its binding must not erase a limit banner.
                # Recovery still requires a freshly depleted allowance.
                screen_quota(info,screen,verified_at=verified_at)
        # A resumed idle TUI may not publish a provider hook until its next turn.
        # Retain only a binding attested by local /status in this exact pane.
        known = {s['id'] for s in found}
        for sid,binding in list(self.bindings.items()):
            terminal = next((t for t in terminals if t.get('handle') == binding.get('terminal')
                and t.get('incarnationId') == binding.get('incarnation')),None)
            if (sid in known or not (binding.get('status_verified') or
                    binding.get('account_verification')=='host-selection-and-launch-home') or not terminal):continue
            try:
                home=pathlib.Path(binding['home']);path=pathlib.Path(binding['path'])
                path.relative_to(home/'sessions')
                account=identity(protected_json(home/'auth.json'));info=read_transcript(path)
                if not account or account['key']!=binding['key'] or info['id']!=sid:continue
                screen=self.rpc.call('terminal.read',{'terminal':terminal['handle'],
                    'expectedIncarnationId':binding['incarnation'],'screen':True,'limit':3500})['terminal']
                text='\n'.join(screen.get('tail',[]))
                goal=read_goal(home,sid)
                screen_quota(info,screen,verified_at=binding.get('verified_at'))
                ready=(terminal.get('connected') and screen.get('source')=='screen'
                    and 'conversation is open in another app' not in text.lower()
                    and (info.get('_screen_quota') or any(marker in text for marker in ('Ask Codex','Working'))))
                if ready:
                    native=self.rpc.call('terminal.agentStatus',{'terminal':terminal['handle']}).get('agentStatus') or {}
                    state=native.get('status') or native.get('state')
                    if native.get('isRunningAgent') is not True:continue
                else:
                    limited=(info.get('status')!='interrupted' and (not goal or goal.get('status') in ('active','usage_limited'))
                        and ((goal and goal.get('status')=='usage_limited')
                        or (info.get('status')=='failed' and recovery_error(info.get('error_kind')))))
                    if not limited:continue
                    try:
                        wait=self.rpc.call('terminal.wait',{'terminal':terminal['handle'],
                            'expectedIncarnationId':binding['incarnation'],'for':'exit','timeoutMs':1}).get('wait')
                    except RpcError as exc:
                        if exc.code != 'timeout':raise
                        continue  # A live shell is not a live Codex chat.
                    if not exited_pane(wait,terminal['handle']):continue
                    state='exited';info['_exited_pane']=True
                    if goal and goal.get('status')=='usage_limited':info.update(status='failed',error_kind='quota')
                info.update(app='orca',title=terminal.get('title') or 'Codex chat',provider='codex',
                    account_key=account['key'],home=str(home),goal_status=goal.get('status') if goal else None,
                    waiting=state in ('waiting','permission','asking','approval','needs-input'),
                    worktree=terminal.get('worktreeId'),tab_id=terminal.get('tabId'),leaf_id=terminal.get('leafId'),
                    pty_id=terminal.get('ptyId'),terminal=terminal['handle'],incarnation=binding['incarnation'],
                    connected=bool(terminal.get('connected')),supported=True,agent_state=state,
                    _goal=goal)
                found.append(info)
            except RpcError as exc:
                if exc.code not in STALE_PANE_ERRORS:raise
            except (OSError,ValueError):continue
        self.live_panes = frozenset((t.get('handle'),t.get('incarnationId')) for t in terminals)
        return found

    def get(self, session_id):
        owners=[s for s in self.discover() if s['id']==session_id]
        return owners[0] if len(owners)==1 else None

    def submit_local(self, terminal, incarnation, text):
        # Settle text before Enter so a redraw cannot swallow the submission.
        base = {'terminal':terminal, 'expectedIncarnationId':incarnation,
                'requireWriteSettlement':True, 'client':{'id':'session-relay', 'type':'desktop'}}
        result = self.rpc.call('terminal.send', {**base, 'text':text})
        if not write_accepted(result):
            raise RuntimeError('Orca rejected the local text write')
        time.sleep(.4)
        result = self.rpc.call('terminal.send', {**base, 'enter':True})
        if not write_accepted(result):
            raise RuntimeError('Orca did not confirm the local Enter write')

    def wait_for_shell_exit(self, terminal, incarnation, sid, timeout=30, *, shutdown_process=None):
        deadline = time.monotonic() + timeout
        pane={'terminal':terminal,'expectedIncarnationId':incarnation}
        while time.monotonic() < deadline:
            time.sleep(.5)
            screen = self.rpc.call('terminal.read', {'terminal':terminal,
                'expectedIncarnationId':incarnation,'screen':True,'limit':3500})['terminal']
            try:
                process = self.rpc.call('terminal.inspectProcess', {'terminal':terminal,
                    'expectedIncarnationId':incarnation,'scanChildProcesses':True})['process']
            except RpcError as exc:
                if exc.code not in ('method_not_found','rpc_method_not_found','unsupported_method','timeout'):raise
                process = None
            agent_running=None
            if (process and process.get('childProcessEvidence')=='children'
                    and re.fullmatch(r'PS .+>\s*',next((row.strip() for row in reversed(screen.get('tail',[])) if row.strip()),''))):
                agent_running=self.rpc.call('terminal.isRunningAgent',{'terminal':terminal,
                    'expectedIncarnationId':incarnation}).get('isRunningAgent')
            if shell_exit_confirmed(screen,sid,process,terminal,incarnation,agent_running=agent_running):return 'shell'
            if (shutdown_process and process and process.get('foregroundExitWatched') is True
                    and (process.get('foregroundProcessEvidence') or {}).get('reason')=='windows_ssh_foreground_unavailable'
                    and shell_exit_confirmed(screen,sid) and shutdown_process_exited(shutdown_process)):
                # Orca can keep the departed Codex marked as foreground on this
                # transport. Confirm the original process exited independently.
                return 'shell'
            echo_prompt=rendered_resume_echo(screen,sid) if shutdown_process else None
            if (echo_prompt and process and (process.get('foregroundProcessEvidence') or {}).get('reason')
                    =='windows_ssh_foreground_unavailable'
                    and str(process.get('foregroundProcess','')).lower() in ('powershell','powershell.exe','pwsh','pwsh.exe')
                    and shutdown_process_exited(shutdown_process)):
                native=self.rpc.call('terminal.read',{**pane,'limit':3500})['terminal']
                last=next((row.strip() for row in reversed(native.get('tail',[])) if row.strip()),'')
                if (last==echo_prompt and shell_exit_confirmed(native,sid)
                        and self.rpc.call('terminal.isRunningAgent',pane).get('isRunningAgent') is False):
                    return 'shell'
            # Some managed panes run Codex as the root process. Its exit footer
            # is then the last output and there will never be a PS prompt.
            try:
                wait=self.rpc.call('terminal.wait',{'terminal':terminal,'expectedIncarnationId':incarnation,
                    'for':'exit','timeoutMs':1}).get('wait')
                if exited_pane(wait,terminal):return 'exited'
            except RpcError as exc:
                if exc.code not in ('method_not_found','rpc_method_not_found','unsupported_method','timeout'):raise
        raise OrcaExitUnverified('Waiting for the original Codex process to exit')

    def close_stalled_quit(self, original, stop, operation, journal):
        """Finish an already requested quit only with fresh, exact shutdown evidence."""
        metadata=operation.get('metadata',{})
        if (metadata.get('shutdown_process') or
                time.time()-operation.get('updated_at',time.time())<30):
            return False
        sid=original['id']
        pane={'terminal':stop['terminal'],'expectedIncarnationId':stop['incarnation']}
        screen_args={**pane,'screen':True,'limit':3500}
        screen=self.rpc.call('terminal.read',screen_args)['terminal']
        if screen.get('source')!='screen' or screen.get('draft'):return False
        inspected=self.rpc.call('terminal.inspectProcess',{**pane,'scanChildProcesses':True})['process']
        evidence=inspected.get('foregroundProcessEvidence') or {}
        if (inspected.get('foregroundExitWatched') is not True
                or str(inspected.get('foregroundProcess','')).lower() not in ('codex','codex.exe')
                or evidence.get('ptyId')!=stop['terminal'] or evidence.get('ptyIncarnationId')!=stop['incarnation']
                or not isinstance(evidence.get('capturedAgeMs'),(int,float))
                or not 0<=evidence['capturedAgeMs']<=2000):
            return False
        native=self.rpc.call('terminal.agentStatus',pane).get('agentStatus') or {}
        status=native.get('status')
        if status not in ('idle','working','running') or native.get('isRunningAgent') is not True:
            return False
        needs_native_footer=status!='idle' or not quit_footer_visible(screen,sid)
        if needs_native_footer and not self.shutdown_footer_in_native_view(screen,sid,pane,operation,evidence):
            return False
        if needs_native_footer:
            owner=self.get(sid)
            if (not owner or owner.get('waiting') or owner.get('terminal')!=stop['terminal']
                    or owner.get('incarnation')!=stop['incarnation'] or owner.get('turn_id')!=stop['turn']):
                return False
        process=find_shutdown_process(sid)
        quit_time=operation['updated_at']
        if not process or process['started']>=int(quit_time*10_000_000)+116_444_736_000_000_000:
            return False
        self.verify_source_stop(original,stop)
        final=self.rpc.call('terminal.read',screen_args)['terminal']
        if not (self.shutdown_footer_in_native_view(final,sid,pane,operation,evidence) if needs_native_footer
                else quit_footer_visible(final,sid)):
            return False
        journal('quit-codex',{**metadata,'shutdown_process':process})
        return terminate_shutdown_process(process)

    def shutdown_footer_in_native_view(self, screen, sid, pane, operation, evidence):
        if (evidence.get('reason')!='windows_ssh_foreground_unavailable'
                or screen.get('source')!='screen' or screen.get('draft')):
            return False
        terminal=self.rpc.call('terminal.show',pane)['terminal']
        last_output=terminal.get('lastOutputAt')
        quit_at=operation.get('updated_at')
        if (terminal.get('executionHostId')!='local' or not isinstance(last_output,(int,float))
                or not isinstance(quit_at,(int,float)) or not 0<=last_output-quit_at*1000<=30_000):
            return False
        native=self.rpc.call('terminal.read',{**pane,'limit':3500})['terminal']
        if not quit_footer_visible(native,sid):return False
        if quit_footer_visible(screen,sid) or shell_exit_confirmed(screen,sid):return True
        # The renderer can retain a bare resume echo after the verified
        # footer while the original foreground process is still unwinding.
        return bool(rendered_resume_echo(screen,sid))

    def replace_exited_pane(self, original, fresh, target, destination, command, journal):
        if not all(original.get(k) for k in ('worktree','tab_id','leaf_id')):
            raise RuntimeError('The exited pane has no verified original layout')
        wait=self.rpc.call('terminal.wait',{'terminal':fresh['terminal'],
            'expectedIncarnationId':fresh['incarnation'],'for':'exit','timeoutMs':1}).get('wait')
        if not exited_pane(wait,fresh['terminal']):raise RuntimeError('The original pane is no longer confirmed exited')
        operation=str(uuid.uuid4())
        journal('resume-process-create-intent',{'session':original['id'],'terminal':fresh['terminal'],
            'incarnation':fresh['incarnation'],'target':target['key'],'operation':operation})
        created=self.rpc.call('terminal.create',{'worktree':original['worktree'],
            'tabId':original['tab_id'],'leafId':original['leaf_id'],'title':original.get('title') or 'Resume',
            'command':command,'env':{'CODEX_HOME':str(target['orca_home']),'ORCA_CODEX_HOME':str(target['orca_home'])},
            'shell':'powershell','startupCommandDelivery':'shell-ready','presentation':'background',
            'resumeProviderSession':{'key':'session_id','id':original['id'],'transcriptPath':str(destination)},
            'launchAgent':'codex','clientMutationId':operation,'reconcileExisting':True})['terminal']
        expected_key=original['tab_id']+':'+original['leaf_id']
        if (created.get('worktreeId')!=original['worktree'] or created.get('tabId')!=original['tab_id']
                or created.get('paneKey')!=expected_key or not created.get('handle') or not created.get('incarnationId')
                or created['handle']==fresh['terminal'] or created['incarnationId']==fresh['incarnation']):
            raise RuntimeError('Orca did not confirm a replacement in the original exited pane')
        journal('resume-process-created',{'session':original['id'],'terminal':created['handle'],
            'incarnation':created['incarnationId'],'pty_id':created.get('ptyId'),
            'target':target['key'],'operation':operation})
        return dict(fresh,terminal=created['handle'],incarnation=created['incarnationId'],pty_id=created.get('ptyId'))

    def wait_for_resumed_context(self, original, destination, previous_turn, timeout=30, on_old_turn=None):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            current=read_transcript(destination)
            turn=current.get('turn_id')
            if turn and turn!=previous_turn and current.get('_context_turn_id')==turn and current.get('_started_turn_id')==turn:
                if current.get('status')=='failed':
                    raise RuntimeError('The resumed turn failed')
                if current.get('status') not in ('running','idle'):
                    raise RuntimeError('The resumed turn did not reach a verifiable state')
                if (current.get('model')!=original.get('model')
                        or current.get('effort')!=original.get('effort')
                        or current.get('model_provider')!=original.get('model_provider')):
                    raise RuntimeError('The resumed turn changed its original model settings')
                if current.get('id')!=original['id'] or current.get('cwd')!=original['cwd']:
                    raise RuntimeError('The resumed turn changed its conversation or workspace')
                if not permission_policy_equal(original,current):
                    raise RuntimeError('The resumed turn changed its original permission policy')
                return current
            if on_old_turn and turn==previous_turn:
                on_old_turn(current)
            time.sleep(.5)
        raise RuntimeError('The resumed turn has no fresh permission context')

    def select_host_account(self, account_id):
        self.rpc.call('accounts.selectCodexForTarget', {
            'accountId':account_id,'target':{'runtime':'host','wslDistro':None}})
        for attempt in range(3):
            if attempt:time.sleep(.5)
            if self.host_account_matches(account_id):return
        raise RuntimeError('Orca did not confirm the destination account for Windows')

    def host_account_matches(self, account_id):
        selected=self.rpc.call('accounts.list',{'refreshUsage':False},timeout=4)['codex']
        by_runtime=selected.get('activeAccountIdsByRuntime')
        active=by_runtime.get('host') if isinstance(by_runtime,dict) else selected.get('activeAccountId')
        return active==account_id

    def pause_goal(self, original, journal, intent=None):
        sid=original['id']
        current=read_goal(original['home'],sid)
        if not current or not goal_owner_preserved(original.get('_goal'),current):
            raise OrcaHandoffSuperseded('The Goal changed before the handoff')
        if intent:
            expected=intent.get('expected')
            if (not isinstance(expected,dict) or expected.get('goal_id')!=current.get('goal_id')
                    or expected.get('status')!='paused'
                    or not goal_progress_preserved(original.get('_goal'),expected)):
                raise RuntimeError('The saved Goal pause intent is invalid')
            if owned_goal_pause(expected,current):return expected
            if (current.get('status')!=original.get('goal_status')
                    or current.get('updated_at_ms')!=intent.get('before_updated_at_ms')
                    or not goal_progress_preserved(expected,current)):
                raise OrcaHandoffSuperseded('The Goal was paused or changed manually')
        else:
            if current.get('status')!=original.get('goal_status'):
                raise OrcaHandoffSuperseded('The Goal was paused or changed before the handoff')
            stamp=max(int(time.time()*1000),current['updated_at_ms']+1)
            expected=dict(current,status='paused',updated_at_ms=stamp)
            intent={'session':sid,'goal_id':current['goal_id'],'before_updated_at_ms':current['updated_at_ms'],
                'expected':expected}
        journal('orca-goal-pause-intent',intent)
        with database_connection(codex_state_home(original['home'])/'goals_1.sqlite') as conn:
            changed=conn.execute(
                "UPDATE thread_goals SET status='paused', updated_at_ms=? WHERE thread_id=? "
                "AND goal_id=? AND status=? AND updated_at_ms=? AND token_budget IS ? "
                "AND tokens_used=? AND time_used_seconds=?",
                (stamp,sid,current['goal_id'],current['status'],current['updated_at_ms'],current['token_budget'],
                 current['tokens_used'],current['time_used_seconds'])).rowcount
            if changed!=1:raise RuntimeError('The Goal changed while recovery was preparing')
        if not owned_goal_pause(expected,read_goal(original['home'],sid)):
            raise RuntimeError('The relay-owned Goal pause could not be verified')
        journal('orca-goal-paused',{'session':sid,'receipt':expected})
        return expected

    def rotate(self, session_ids, target, journal, *, repair_depleted_idle=False):
        sessions = [self.get(sid) for sid in session_ids]
        if any(s and (proxy_session(s) or s['status'] == 'interrupted') for s in sessions):
            raise RuntimeError('A selected chat uses another provider or was stopped manually')
        if any(not s or s['waiting'] or s.get('is_child') or (not s.get('connected') and not s.get('_exited_pane')) for s in sessions):
            raise RuntimeError('A selected Orca chat is unavailable or waiting for you')
        if any(s.get('goal_status') not in (None, 'active', 'usage_limited') for s in sessions):
            raise RuntimeError('A selected Goal was paused, completed, or reached its own budget')
        if not target.get('orca_id'):
            # A CLI pane can use the user's normal Codex home without a saved
            # Orca profile. Reuse that exact verified home after its reset.
            homes={s['home'] for s in sessions}
            if any(s.get('account_key')!=target['key'] for s in sessions) or len(homes)!=1:
                raise RuntimeError('This destination account is not saved in Orca')
            target=dict(target,orca_home=next(iter(homes)))
        repair_ids=set()
        if repair_depleted_idle:
            for s in sessions:
                if s['status']!='idle':continue
                record=self.accounts.find(s.get('account_key'))
                if not record:raise RuntimeError('The stopped chat account cannot be verified')
                quota=self.accounts.probe(record,force=True,home=s['home'])
                if not quota.get('valid') or not any(isinstance(quota.get(k),(int,float)) and quota[k]<=0 for k in ('five_remaining','weekly_remaining')):
                    raise RuntimeError('Explicit recovery requires a freshly verified depleted account')
                repair_ids.add(s['id'])
        if any(s['id'] not in repair_ids and s['status'] != 'running' and s.get('error_kind') not in ('quota', 'login') and s.get('goal_status')!='usage_limited' for s in sessions):
            raise RuntimeError('A selected chat is no longer working or stopped by a usage/login error')
        for session in sessions: resume_arguments(session)  # Validate before stopping anything.
        target_home = pathlib.Path(target['orca_home'])
        check = identity(protected_json(target_home / 'auth.json'))
        if not check or check['key'] != target['key']: raise RuntimeError('The Orca destination login changed')
        for index, original in enumerate(sessions):
            fresh=self.get(original['id'])
            if (not fresh or fresh.get('model')!=original.get('model')
                    or fresh.get('effort')!=original.get('effort')
                    or not permission_policy_equal(original,fresh)):
                raise RuntimeError('The original session settings changed before recovery')
            if fresh.get('status')=='interrupted':
                raise OrcaHandoffSuperseded('The Orca chat was stopped manually')
            if fresh.get('turn_id')!=original.get('turn_id'):
                # Codex may start a fresh Goal turn between discovery and the
                # first recovery check. Rebase on that same pane and let it run.
                if (fresh.get('goal_status')!=original.get('goal_status')
                        or not goal_owner_preserved(original.get('_goal'),fresh.get('_goal'))):
                    raise OrcaHandoffSuperseded('The Goal changed before recovery')
                sessions[index]=fresh
        for original in sessions: inherit_project_trust(original['home'], target_home, original['cwd'])
        journal('orca-recovery-context', {'context':{s['id']:dict(s) for s in sessions}})
        recovered = []
        for original in sessions:
            sid = original['id']
            fresh = self.get(sid)
            if not fresh or fresh['pty_id'] != original['pty_id'] or fresh['incarnation'] != original['incarnation'] or fresh['waiting']:
                raise RuntimeError('The original Orca pane changed before recovery')
            if (fresh.get('model')!=original.get('model') or fresh.get('effort')!=original.get('effort')
                    or not permission_policy_equal(original,fresh)):
                raise RuntimeError('The original session permission policy changed before recovery')
            if (fresh.get('goal_status')!=original.get('goal_status')
                    or not goal_progress_preserved(original.get('_goal'),fresh.get('_goal'))):
                raise OrcaHandoffSuperseded('The Goal changed before recovery')
            if fresh['status']=='running':
                journal('orca-awaiting-turn',{'session':sid,'turn':fresh.get('turn_id')})
                raise OrcaHandoffPending('Waiting for the current Orca turn to finish before switching accounts')
            current=read_transcript(fresh['path'])
            if current.get('turn_id')!=original.get('turn_id') or current['status']=='interrupted':
                raise OrcaHandoffSuperseded('The Orca chat was stopped manually')
            if (current['status']=='failed' and not recovery_error(current.get('error_kind'))
                    or current['status'] not in ('idle','failed')):
                raise OrcaHandoffSuperseded('The Orca chat stopped or changed before handoff')
            stop={'session':sid,'terminal':fresh['terminal'],'incarnation':fresh['incarnation'],
                'turn':current.get('turn_id'),'event_pos':current.get('event_pos'),
                'status':current['status'],'error_kind':current.get('error_kind'),'pause_receipt':None}
            journal('orca-stop-confirmed',stop)
            if original.get('goal_status')=='active':
                stop['pause_receipt']=self.pause_goal(original,journal)
                journal('orca-stop-confirmed',stop)
            exited=self.quit_source(original,fresh,stop,journal)
            self.launch_destination(original,fresh,target,exited,journal)
            recovered.append(sid)
        return recovered

    def source_stop(self, original, pause_receipt=None):
        current=read_transcript(original['path'])
        goal=read_goal(original['home'],original['id'])
        if current['status']=='interrupted' or pause_receipt and not owned_goal_pause(pause_receipt,goal):
            raise OrcaHandoffSuperseded('The Orca chat or Goal was paused manually')
        if not pause_receipt and not goal_owner_preserved(original.get('_goal'),goal):
            raise OrcaHandoffSuperseded('The Goal changed during handoff')
        if current['status']=='running':return None
        if current['status'] not in ('idle','failed'):
            raise OrcaHandoffSuperseded('The original turn stopped for a reason that needs review')
        if current['status']=='failed' and not recovery_error(current.get('error_kind')):
            raise OrcaHandoffSuperseded('The original turn failed for a reason other than quota or login')
        return {'session':original['id'],'terminal':original['terminal'],
            'incarnation':original['incarnation'],'turn':current.get('turn_id'),
            'event_pos':current.get('event_pos'),'status':current['status'],
            'error_kind':current.get('error_kind'),'pause_receipt':pause_receipt}

    def verify_source_stop(self, original, stop):
        current=read_transcript(original['path'])
        if (current.get('turn_id'),current.get('event_pos'),current['status'])!=(
                stop['turn'],stop['event_pos'],stop['status']):
            raise RuntimeError('The original turn changed during handoff')
        goal=read_goal(original['home'],original['id'])
        if stop.get('pause_receipt'):
            if not owned_goal_pause(stop['pause_receipt'],goal):
                raise OrcaHandoffSuperseded('The original Goal pause changed during handoff')
        elif (not goal_owner_preserved(original.get('_goal'),goal)
                or goal and goal.get('status')!='usage_limited'):
            raise OrcaHandoffSuperseded('The original Goal changed during handoff')
        return goal

    def quit_source(self, original, fresh, stop, journal):
        self.verify_source_stop(original,stop)
        sid=original['id']
        metadata={'session':sid,'terminal':fresh['terminal']}
        if fresh.get('_exited_pane'):
            exit_kind='exited'
        else:
            screen_args={'terminal':fresh['terminal'],'expectedIncarnationId':fresh['incarnation'],
                'screen':True,'limit':2500}
            screen=self.rpc.call('terminal.read',screen_args)['terminal']
            if screen.get('source')=='screen' and not screen.get('draft') and quota_reminder(screen):
                self.rpc.call('terminal.send', {'terminal':fresh['terminal'], 'expectedIncarnationId':fresh['incarnation'],
                    'text':'\x1b', 'requireWriteSettlement':True, 'client':{'id':'session-relay','type':'desktop'}})
                time.sleep(.5)
                screen=self.rpc.call('terminal.read',screen_args)['terminal']
            if not idle_tui(screen) or 'esc back' in '\n'.join(screen.get('tail',[])).lower():
                raise OrcaHandoffPending('Waiting for an empty Codex prompt before switching accounts')
            self.verify_source_stop(original,stop)
            journal('quit-codex',metadata)
            self.submit_local(fresh['terminal'], fresh['incarnation'], '/quit')
            exit_kind=self.wait_for_shell_exit(fresh['terminal'],fresh['incarnation'],sid)
        exited=dict(stop,exit_kind=exit_kind)
        journal('orca-exit-confirmed',exited)
        return exited

    def launch_destination(self, original, fresh, target, stop, journal):
        sid=original['id']
        target_home=pathlib.Path(target['orca_home'])
        pause_receipt=stop.get('pause_receipt')
        exit_kind=stop['exit_kind']
        settled_goal=self.verify_source_stop(original,stop)
        source_path=pathlib.Path(original['path'])
        relative = source_path.relative_to(pathlib.Path(original['home']) / 'sessions')
        destination = target_home / 'sessions' / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        journal('preserve-session', {'session':sid,'target':target['key'],'settled_goal':settled_goal})
        if destination.exists():
            if read_transcript(destination)['id'] != sid: raise RuntimeError('Conflicting destination transcript')
            if not os.path.samefile(source_path, destination):
                if destination.read_bytes() != source_path.read_bytes(): raise RuntimeError('The destination has a different version of this chat')
        else:
            try: os.link(source_path, destination)
            except OSError: shutil.copy2(source_path, destination)
        if settled_goal and read_goal(target_home,sid)!=settled_goal:
            transfer_goal(original['home'],target_home,sid,expected=settled_goal)
        goal=read_goal(target_home,sid)
        if goal!=settled_goal or pause_receipt and not owned_goal_pause(pause_receipt,goal):
            raise RuntimeError('The Goal changed during the account handoff')
        if target.get('orca_id') and not self.host_account_matches(target['orca_id']):
            self.select_host_account(target['orca_id'])
        args = resume_arguments(original)
        # Using a shell command and an explicit home avoids an implicit default-account launch.
        command=('Set-Location -LiteralPath '+powershell_quote(original['cwd'])+' -ErrorAction Stop; '
            '$env:CODEX_HOME='+powershell_quote(target_home)+'; '
            '$env:ORCA_CODEX_HOME='+powershell_quote(target_home)+'; '
            '& '+powershell_quote(codex_binary())+' '+' '.join(powershell_quote(a) for a in args))
        if exit_kind=='exited':
            fresh=self.replace_exited_pane(original,fresh,target,destination,command,journal)
        handle = fresh['terminal']
        if exit_kind=='shell':
            journal('resume-process', {'session': sid, 'terminal': handle, 'target': target['key']})
            self.submit_local(handle, fresh['incarnation'], command)

        self.verify_destination(original,fresh,target,destination,journal)
        journal('orca-destination-verified',{'session':sid,'goal':goal})
        self.continue_destination(original,fresh,target,destination,stop,goal,journal)

    def verify_destination(self, original, fresh, target, destination, journal):
        sid=original['id']
        target_home=pathlib.Path(target['orca_home'])
        handle=fresh['terminal']
        pane={'terminal':handle,'expectedIncarnationId':fresh['incarnation']}
        deadline = time.monotonic() + 35
        earliest_ready = time.monotonic() + 2
        while time.monotonic() < deadline:
            time.sleep(.7)
            running = self.rpc.call('terminal.isRunningAgent', pane).get('isRunningAgent')
            screen = self.rpc.call('terminal.read', {**pane, 'screen': True, 'limit': 6000})['terminal']
            text = '\n'.join(screen.get('tail', []))
            if 'conversation is open in another app' in text.lower(): raise RuntimeError('The original chat is already running in another process')
            if time.monotonic() >= earliest_ready and running and ('Ask Codex' in text or 'Working' in text): break
        else: raise RuntimeError('Codex did not become ready in the same pane')
        verified=self.get(sid)
        account_verification='provider-session'
        if (not verified or verified['terminal']!=handle or verified['incarnation']!=fresh['incarnation']
                or verified['account_key']!=target['key'] or verified.get('cwd')!=original['cwd']):
            host_confirmed=bool(target.get('orca_id') and self.host_account_matches(target['orca_id']))
            actual=identity(protected_json(target_home/'auth.json'))
            same_login=bool(actual and actual['key']==target['key']==original.get('account_key'))
            if host_confirmed:
                if not actual or actual.get('key')!=target['key']:
                    raise RuntimeError('The selected Orca account does not match the destination login')
                # This pane was relaunched with CODEX_HOME set to target_home.
                # The shared transcript can still resolve to the old profile,
                # and a fast Goal turn can finish before agentStatus refreshes.
                account_verification='host-selection-and-launch-home'
            elif same_login:
                account_verification='same-login'
            else:
                observed=self.rpc.call('terminal.agentStatus',pane).get('agentStatus') or {}
                observed_status=observed.get('status') or observed
                observed_state=observed_status if isinstance(observed_status,str) else observed_status.get('state')
                if observed_state in ('working','running'):
                    raise RuntimeError('The running destination account could not be confirmed without interrupting its turn')
                # Shared Orca history can report the old home. Verify the exact
                # pane with a local command only when it is not running a turn.
                request_id=getattr(self,'_status_request_id',None) or str(uuid.uuid4())
                if not getattr(self,'_status_already_sent',False):
                    if observed_state not in ('idle','done') or not idle_tui(screen):
                        raise RuntimeError('The destination is not at an empty Codex prompt for account verification')
                    journal('verify-account-intent', {'session': sid, 'target': target['key'],
                        'request_id':request_id})
                    result=self.rpc.call('terminal.send',{'terminal':handle,'expectedIncarnationId':fresh['incarnation'],
                        'text':'/status','enter':True,'requireWriteSettlement':True,
                        'client':{'id':'session-relay','type':'desktop'}},
                        envelope={'orchestrationRequestId':request_id})
                    if not write_accepted(result):raise RuntimeError('Orca did not deliver the local status command')
                    journal('verify-account-sent', {'session': sid, 'target': target['key'],
                        'request_id':request_id})
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    time.sleep(.5)
                    screen=self.rpc.call('terminal.read',{'terminal':handle,'expectedIncarnationId':fresh['incarnation'],
                        'screen':True,'limit':8000})['terminal']
                    if screen.get('source')!='screen':continue
                    text='\n'.join(screen.get('tail',[]))
                    normalized=re.sub(r'\s+','',text).casefold().replace('/','\\')
                    home=str(target_home).replace(str(pathlib.Path.home()),'~',1)
                    home_proof='agents.md:'+re.sub(r'\s+','',home).casefold().replace('/','\\')+'\\agents.md'
                    label=re.sub(r'\s+','',target['label']).casefold()
                    if ('session:'+sid.casefold() in normalized
                            and (home_proof in normalized or 'account:'+label+'(' in normalized)):
                        break
                else: raise RuntimeError('Could not verify the resumed conversation and account in Codex status')
                account_verification='local-status'
        actual=identity(protected_json(target_home/'auth.json'))
        if not actual or actual['key']!=target['key']:
            raise RuntimeError('The resumed account did not match the destination login')
        observed = self.rpc.call('terminal.agentStatus',pane).get('agentStatus') or {}
        self.bindings[sid] = {'terminal': handle, 'incarnation': fresh['incarnation'], 'verified_at':time.time(), 'observed_at':observed.get('updatedAt') or 0,
            'key': target['key'], 'home': str(target_home), 'path': str(destination),'source_path':original['path'],
            'status_verified':account_verification=='local-status','account_verification':account_verification}
        atomic_json(LOCALDATA / 'orca-bindings.json', self.bindings)

    def confirm_goal_menu(self, target, destination, goal, receipt, journal, current):
        if (not goal or goal.get('status') not in ('paused','usage_limited')
                or receipt.get('goal_confirmation_intent') or not isinstance(receipt.get('event_pos'),int)
                or current.get('event_pos')!=receipt['event_pos']
                or current.get('status')=='running'):
            return
        sid=receipt['session']
        handle=receipt['terminal']
        incarnation=receipt['incarnation']
        binding=self.bindings.get(sid,{})
        if (binding.get('key')!=target['key'] or binding.get('path')!=str(destination)
                or binding.get('terminal')!=handle or binding.get('incarnation')!=incarnation):
            return
        screen_args={'terminal':handle,'expectedIncarnationId':incarnation,'screen':True,'limit':8000}
        screen=self.rpc.call('terminal.read',screen_args)['terminal']
        if not selected_goal_resume_menu(screen,goal.get('objective')):
            return
        home=target['orca_home']
        actual=identity(protected_json(pathlib.Path(home)/'auth.json'))
        if (not actual or actual.get('key')!=target['key']
                or target.get('orca_id') and not self.host_account_matches(target['orca_id'])
                or read_goal(home,sid)!=goal):
            return
        latest=read_transcript(destination)
        if ((latest.get('id'),latest.get('turn_id'),latest.get('event_pos'))
                !=(sid,receipt['turn'],receipt['event_pos'])):
            return
        screen=self.rpc.call('terminal.read',screen_args)['terminal']
        if not selected_goal_resume_menu(screen,goal.get('objective')):
            return
        # Persist before sending Enter. A crash or ambiguous write must never
        # replay a key that might now land in the main prompt.
        receipt['goal_confirmation_intent']=True
        journal('continuation-accepted',receipt)
        result=self.rpc.call('terminal.send',{'terminal':handle,'expectedIncarnationId':incarnation,
            'enter':True,'requireWriteSettlement':True,'client':{'id':'session-relay','type':'desktop'}})
        if not write_accepted(result):
            raise RuntimeError('Orca could not confirm delivery of the Goal menu selection')

    def continue_destination(self, original, fresh, target, destination, stop, goal, journal):
        sid=original['id']
        target_home=pathlib.Path(target['orca_home'])
        handle=fresh['terminal']
        replacement = read_transcript(destination)
        if replacement['status']=='interrupted' and (
                replacement.get('turn_id'),replacement.get('event_pos'))!=(stop['turn'],stop['event_pos']):
            raise RuntimeError('The resumed chat was stopped manually')
        current_goal = read_goal(target_home, sid)
        if not goal_owner_preserved(goal,current_goal):
            raise RuntimeError('The Goal changed before continuation')
        original_turn=original.get('turn_id')
        # A fresh turn may have started automatically. Its own turn_context,
        # not the copied source context, must confirm the launch policy.
        if (replacement['status']=='running'
                or (replacement.get('turn_id') and replacement.get('turn_id')!=original_turn)):
            replacement=self.wait_for_resumed_context(original,destination,original_turn)
        else:
            observed = self.rpc.call('terminal.agentStatus',{'terminal':handle,
                'expectedIncarnationId':fresh['incarnation']}).get('agentStatus') or {}
            observed_status = observed.get('status') or observed
            observed_state = observed_status if isinstance(observed_status,str) else observed_status.get('state')
            if observed_state in ('waiting','permission','asking','approval','needs-input'):
                raise RuntimeError('The resumed chat is waiting for user input or approval')
            latest = read_transcript(destination)
            if (latest.get('turn_id') and latest.get('turn_id')!=original_turn) or latest.get('status')=='running':
                replacement=self.wait_for_resumed_context(original,destination,original_turn)
            elif latest.get('event_pos') != replacement.get('event_pos'):
                raise RuntimeError('The resumed turn changed before continuation')
            else:
                if goal and read_goal(target_home,sid)!=goal:
                    raise RuntimeError('The destination Goal pause is no longer owned by the relay')
                # The launch arguments explicitly reconstruct the verified
                # legacy policy; the old copied context is not proof of a
                # new turn's permissions.
                receipt={'session':sid,'terminal':handle,'incarnation':fresh['incarnation'],
                    'turn':replacement.get('turn_id'),'goal':bool(goal),'request_id':str(uuid.uuid4()),
                    'event_pos':replacement.get('event_pos')}
                supplied=getattr(self,'_continuation_receipt',None)
                if supplied and supplied.get('session')==sid and supplied.get('turn')==receipt['turn']:
                    receipt=supplied
                journal('send-continuation', receipt)
                result = self.rpc.call('terminal.send', {'terminal': handle, 'expectedIncarnationId': fresh['incarnation'],
                    'text': '/goal resume' if goal else 'continue', 'enter': True, 'agentPrompt': True,
                    'requireWriteSettlement': True, 'waitSubmitMs': 5000,
                    'client': {'id': 'session-relay', 'type': 'desktop'}},
                    envelope={'orchestrationRequestId': receipt['request_id']})
                if not write_accepted(result): raise RuntimeError('Orca did not confirm the continuation')
                journal('continuation-accepted',receipt)
                def confirm(current):
                    self.confirm_goal_menu(target,destination,goal,receipt,journal,current)

                replacement=self.wait_for_resumed_context(original,destination,original_turn,
                    on_old_turn=confirm if goal else None)
        self.record_recovered_turn(sid,target,goal,replacement,journal)

    def record_recovered_turn(self, sid, target, goal, replacement, journal):
        target_home=pathlib.Path(target['orca_home'])
        current_goal=read_goal(target_home,sid)
        actual=identity(protected_json(target_home/'auth.json'))
        if (not actual or actual['key']!=target['key']
                or target.get('orca_id') and not self.host_account_matches(target['orca_id'])):
            raise RuntimeError('The destination account changed during continuation')
        goal_active=current_goal and current_goal.get('status')=='active'
        goal_completed=bool(goal and current_goal and goal_completed_by_resumed_turn(goal,current_goal,replacement))
        if not goal_progress_preserved(goal,current_goal) or goal and not (goal_active or goal_completed):
            raise RuntimeError('The original Goal is no longer active after continuation')
        journal('session-recovered', {'session':sid,'target':target['key'],'turn':replacement['turn_id'],
            'goal_id':current_goal.get('goal_id') if current_goal else None,
            'goal_status':current_goal.get('status') if current_goal else None})

    def reconcile_handoff(self, operation, target, journal):
        phase=operation['phase']
        sid=operation['metadata'].get('session')
        if phase=='select-account' and not sid and len(operation.get('sessions',[]))==1:
            sid=operation['sessions'][0]
        original=operation.get('orca_recovery_context',{}).get(sid)
        stop=operation.get('orca_stop_receipts',{}).get(sid)
        if not original:return False
        if phase=='select-account':
            if not stop:return False
            phase='orca-stop-confirmed'
        if phase=='orca-awaiting-turn':
            source=self.get(sid)
            if not source:return False
            goal=source.get('_goal')
            if (source.get('status')=='interrupted' or source.get('goal_status')=='paused'
                    or source.get('waiting') or source.get('is_child')
                    or any(source.get(k)!=original.get(k) for k in
                        ('terminal','incarnation','pty_id','home','account_key','cwd','model','effort','model_provider'))
                    or not permission_policy_equal(original,source)
                    or not goal_owner_preserved(original.get('_goal'),goal)):
                raise OrcaHandoffSuperseded('The Orca chat or Goal was paused or changed during handoff')
            stop=self.source_stop(original)
            if stop is None:return False
            original=dict(original,status=source.get('status'),turn_id=source.get('turn_id'),
                event_pos=source.get('event_pos'),error_kind=source.get('error_kind'),
                goal_status=source.get('goal_status'),_goal=goal)
            operation.setdefault('orca_recovery_context',{})[sid]=original
            journal('orca-stop-confirmed',stop)
            phase='orca-stop-confirmed'
        if not stop:return False
        if phase in ('orca-goal-pause-intent','orca-goal-paused'):
            if phase=='orca-goal-pause-intent':
                receipt=self.pause_goal(original,journal,intent=operation.get('metadata'))
            else:
                receipt=(operation.get('metadata') or {}).get('receipt')
                if not owned_goal_pause(receipt,read_goal(original['home'],sid)):
                    raise OrcaHandoffSuperseded('The Goal pause was changed manually')
            stop=dict(stop,pause_receipt=receipt)
            operation.setdefault('orca_stop_receipts',{})[sid]=stop
            journal('orca-stop-confirmed',stop)
            phase='orca-stop-confirmed'
        if phase=='orca-stop-confirmed':
            if original.get('goal_status')=='active' and not stop.get('pause_receipt'):
                intent=operation.get('metadata') if operation.get('phase')=='orca-goal-pause-intent' else None
                receipt=self.pause_goal(original,journal,intent=intent)
                stop=dict(stop,pause_receipt=receipt)
                operation.setdefault('orca_stop_receipts',{})[sid]=stop
                journal('orca-stop-confirmed',stop)
            fresh=self.get(sid)
            if (not fresh or fresh.get('waiting') or not fresh.get('connected')
                    or any(fresh.get(k)!=original.get(k) for k in ('terminal','incarnation','pty_id',
                        'home','account_key','cwd','turn_id','model','effort','model_provider'))
                    or not permission_policy_equal(original,fresh)):
                return False
            screen=self.rpc.call('terminal.read',{'terminal':fresh['terminal'],
                'expectedIncarnationId':fresh['incarnation'],'screen':True,'limit':2500})['terminal']
            if not idle_tui(screen) and not quota_reminder(screen):return False
            exited=self.quit_source(original,fresh,stop,journal)
        elif phase in ('quit-codex','orca-exit-confirmed','preserve-session'):
            # A lost reply cannot authorize another /quit.
            previous_exit=operation.get('orca_exit_receipts',{}).get(sid)
            if phase!='quit-codex' and not previous_exit:return False
            if any(stop.get(k)!=original.get(k) or not stop.get(k) for k in ('terminal','incarnation')):
                return False
            self.verify_source_stop(original,stop)
            try:
                kind=self.wait_for_shell_exit(stop['terminal'],stop['incarnation'],sid,timeout=2,
                    shutdown_process=(operation.get('metadata') or {}).get('shutdown_process')
                    or (previous_exit or {}).get('shutdown_process'))
            except OrcaExitUnverified:
                if phase=='quit-codex':
                    self.close_stalled_quit(original,stop,operation,journal)
                return False
            if previous_exit and previous_exit.get('exit_kind')!=kind:return False
            exited=dict(stop,exit_kind=kind)
            shutdown_process=(operation.get('metadata') or {}).get('shutdown_process') or (previous_exit or {}).get('shutdown_process')
            if shutdown_process:exited['shutdown_process']=shutdown_process
            if phase=='quit-codex':journal('orca-exit-confirmed',exited)
        elif phase in ORCA_STARTUP_PHASES:
            pane=operation.get('orca_target_panes',{}).get(sid)
            if not pane:return False
            destination=pathlib.Path(target['orca_home'])/'sessions'/pathlib.Path(original['path']).relative_to(
                pathlib.Path(original['home'])/'sessions')
            # Preserve explicit None for chats that had no Goal. Older
            # journals can recover a quota-limited Goal from the original
            # stop instead of treating a missing pause receipt as no Goal.
            prepared=operation.get('orca_preserved_goals',{})
            verified=operation.get('orca_destination_goals',{})
            if sid in verified:
                goal=verified[sid]
            elif sid in prepared:
                goal=prepared[sid]
            else:
                goal=stop.get('pause_receipt')
                if goal is None and original.get('_goal') is not None:
                    goal=self.verify_source_stop(original,stop)
            if phase not in ('orca-destination-verified','send-continuation','continuation-accepted'):
                self._status_request_id=(operation.get('metadata') or {}).get('request_id')
                # Raw terminal writes have no reliable replay on old hosts.
                self._status_already_sent=phase in ('verify-account-intent','verify-account-sent')
                try:self.verify_destination(original,pane,target,destination,journal)
                finally:
                    self._status_request_id=None;self._status_already_sent=False
                journal('orca-destination-verified',{'session':sid,'goal':goal})
            elif phase=='orca-destination-verified':
                binding=self.bindings.get(sid,{})
                if (not (binding.get('status_verified') or
                            binding.get('account_verification')=='host-selection-and-launch-home')
                        or binding.get('key')!=target['key']
                        or binding.get('path')!=str(destination)
                        or any(binding.get(k)!=pane[k] for k in ('terminal','incarnation'))):
                    return False
                row=self.get(sid)
                if not row or row.get('waiting') or not row.get('connected') or row['account_key']!=target['key']:
                    return False
            if phase=='continuation-accepted':
                current=read_transcript(destination)
                old_turn=stop.get('turn')
                turn=current.get('turn_id')
                if turn and turn==old_turn:
                    self.confirm_goal_menu(target,destination,goal,
                        operation['metadata'],journal,current)
                    return False
                if (not turn or turn==old_turn or current.get('_context_turn_id')!=turn
                        or current.get('_started_turn_id')!=turn):return False
                replacement=self.wait_for_resumed_context(original,destination,old_turn,timeout=1)
                self.record_recovered_turn(sid,target,goal,replacement,journal)
                return True
            if phase=='send-continuation':
                self._continuation_receipt=operation.get('metadata',{})
            try:
                self.continue_destination(original,pane,target,destination,stop,goal,journal)
            finally:
                self._continuation_receipt=None
            return True
        else:return False
        self.launch_destination(original,original,target,exited,journal)
        return True
    def close(self): pass
