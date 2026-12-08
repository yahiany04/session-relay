"""Exercise the complete Orca handoff against deterministic native RPC responses."""
import contextlib
import itertools
import pathlib
import tempfile
import unittest
from unittest.mock import patch
import orca_adapter as module


class NativeFixture:
    def __init__(self, root, *, error='quota', outcome='running', goal=False, auto_goal=False,
            custom_shell=False, direct_pane=False, post_policy_mismatch=False,
            missing_fresh_context=False,post_context_changes=None,interrupt_goal=None,status_required=False,
            auto_goal_completed=False,stale_provider_identity=False,goal_menu=None):
        self.root=root;self.stage='original';self.outcome=outcome;self.auto_goal=auto_goal
        self.auto_goal_completed=auto_goal_completed;self.stale_provider_identity=stale_provider_identity
        self.custom_shell=custom_shell
        self.direct_pane=direct_pane
        self.post_policy_mismatch=post_policy_mismatch
        self.missing_fresh_context=missing_fresh_context
        self.post_context_changes=post_context_changes or {}
        self.calls=[];self.pending='';self.submissions=0
        self.interrupt_goal=interrupt_goal
        self.status_required=status_required
        self.settled_status=None
        self.request_results={};self.accepted_prompt_ids=[]
        self.goal_menu=goal_menu
        self.menu_confirms=0
        self.source=root/'old/sessions/2026/test.jsonl';self.source.parent.mkdir(parents=True)
        self.source.write_text('{"type":"session_meta","payload":{"id":"chat"}}\n')
        self.target={'key':'new','orca_id':'native-new','orca_home':str(root/'new')}
        (root/'new').mkdir();(root/'new/auth.json').write_text('{}')
        self.original={'id':'chat','status':'failed','error_kind':error,'turn_id':'old-turn','event_pos':10,
            'model':'chosen-model','effort':'xhigh','model_provider':'openai','approval_policy':'never',
            'sandbox_policy':{'type':'danger-full-access'},'waiting':False,'is_child':False,'connected':True,
            'permission_profile':{'type':'disabled'},
            'active_permission_profile':{'id':':danger-full-access'},'_context_turn_id':'old-turn',
            'cwd':str(root),'home':str(root/'old'),'path':str(self.source),'account_key':'old',
            'pty_id':'pty','terminal':'pane','incarnation':'inc','goal_status':'usage_limited' if goal else None,
            'worktree':'work','tab_id':'tab','leaf_id':'leaf'}
        self.goals={}
        if goal:
            g={'goal_id':'existing-goal','objective':'Continue the existing task','status':'usage_limited','token_budget':1000,'tokens_used':75,
                'time_used_seconds':20,'created_at_ms':1,'updated_at_ms':2}
            self.goals[str(root/'old')]=g
            self.original['_goal']=dict(g)
        else:self.original['_goal']=None
        if interrupt_goal:
            self.original.update(status='running',error_kind=None,goal_status='active')
            self.goals[str(root/'old')]['status']='active'
            self.original['_goal']['status']='active'

    def get(self, sid):
        row=dict(self.original)
        if self.settled_status:row.update(status=self.settled_status,event_pos=15)
        if self.stage in ('launched','status','submitted') and not (self.status_required and self.stage=='launched'):
            home=self.target.get('orca_home') or str(self.root/'old')
            if not self.stale_provider_identity:
                row.update(account_key='new',home=home,path=str(self.root/'new/sessions/2026/test.jsonl'))
            if self.auto_goal:
                row.update(status='running',turn_id='automatic-turn',goal_status='active')
            if self.auto_goal_completed:
                row.update(status='idle',turn_id='automatic-turn',goal_status='complete')
        return row

    def transcript(self, path):
        row=dict(self.original)
        if self.settled_status:row.update(status=self.settled_status,event_pos=15)
        if self.stage=='submitted' and self.outcome!='missing':
            row.update(turn_id='continued-turn',status=self.outcome,event_pos=20)
        elif self.auto_goal and self.stage in ('launched','status'):
            row.update(turn_id='automatic-turn',status='running',event_pos=20)
        elif self.auto_goal_completed and self.stage=='launched':
            row.update(turn_id='automatic-turn',status='idle',event_pos=20)
        new_turn=row.get('turn_id')!=self.original.get('turn_id')
        if new_turn:
            row['_started_turn_id']=row['turn_id']
            row['_context_turn_id']=('old-turn' if self.missing_fresh_context else row['turn_id'])
            row['_turn_started_at_ms']=200
            if self.post_policy_mismatch:
                row.update(sandbox_policy={'type':'read-only'},permission_profile=None,
                    active_permission_profile=None)
            row.update(self.post_context_changes)
        return row

    def read_goal(self, home, sid):
        row=self.goals.get(str(home))
        if row and self.auto_goal and self.stage=='launched':row['status']='active'
        if row and self.auto_goal_completed and self.stage=='launched':
            row.update(status='complete',tokens_used=100,time_used_seconds=21,updated_at_ms=300)
        return dict(row) if row else None

    def transfer_goal(self, old, new, sid, **kwargs):
        if str(old) in self.goals:self.goals[str(new)]=dict(self.goals[str(old)])

    @contextlib.contextmanager
    def database(self, path):
        fixture=self
        class Connection:
            def execute(self, sql, params):
                g=fixture.goals[str(pathlib.Path(path).parent)]
                if "SET status='paused'" in sql:
                    g.update(status='paused',updated_at_ms=params[0])
                else:g['status']='active'
                return type('Result',(),{'rowcount':1})()
        yield Connection()

    def call(self, method, params=None, **kwargs):
        self.calls.append((method,params))
        request_id=(kwargs.get('envelope') or {}).get('orchestrationRequestId')
        if method=='terminal.send' and request_id in self.request_results:
            return self.request_results[request_id]
        if method=='accounts.selectCodexForTarget':return {}
        if method=='accounts.list':return {'codex':{'activeAccountId':'other',
            'activeAccountIdsByRuntime':{'host':'native-new'}}}
        if method=='terminal.agentStatus':return {'agentStatus':{'state':
            'working' if self.auto_goal and self.stage=='launched' else 'idle'}}
        if method=='terminal.isRunningAgent':return {'isRunningAgent':self.stage!='quit'}
        if method=='terminal.inspectProcess':return {'process':{'foregroundProcess':None if self.direct_pane else 'pwsh.exe','hasChildProcesses':False}}
        if method=='terminal.wait':return {'wait':{'handle':params['terminal'],'condition':'exit','satisfied':self.direct_pane,'status':'exited' if self.direct_pane else 'running'}}
        if method=='terminal.create':
            self.stage='launched'
            return {'terminal':{'handle':'replacement','incarnationId':'replacement-inc','ptyId':'replacement-pty','worktreeId':'work','tabId':'tab','paneKey':'tab:leaf'}}
        if method=='terminal.read':
            if self.stage=='quit':tail=['Token usage: total=123','To continue this session, run codex resume','chat']+([] if self.direct_pane else ['repo ❯' if self.custom_shell else 'PS C:\\test>'])
            elif self.stage=='status':tail=['Session: chat','Account: new-label (Plus)','Ask Codex']
            elif self.auto_goal and self.stage=='launched':tail=['Working']
            elif self.stage=='goal-menu':
                objective=['Continue the existing','task'] if self.goal_menu!='wrong-goal' else ['Different task']
                selected=self.goal_menu!='leave-paused'
                tail=['Resume paused goal?','Goal: '+objective[0],*objective[1:],'',
                    ('› ' if selected else '  ')+'1. Resume goal  Mark it active and continue when idle',
                    ('  ' if selected else '› ')+'2. Leave paused  Keep it paused; use /goal resume later','',
                    'enter select · esc back']
                if self.goal_menu=='overlay':
                    overlay=[]
                    for line in tail:
                        left='Existing transcript text'.ljust(47)
                        if line.startswith('› '):left=left[:45]+'› ';line=line[2:]
                        overlay.append(left+line if line else '')
                    tail=overlay
            else:tail=['\u203a Ask Codex']
            return {'terminal':{'source':'screen','tail':tail}}
        if method=='terminal.send':
            if params.get('text')=='/status':
                self.stage='status'
            elif params.get('agentPrompt'):
                self.submissions+=1
                if request_id:self.accepted_prompt_ids.append(request_id)
                if self.outcome=='rejected':
                    result={'send':{'accepted':False}}
                    if request_id:self.request_results[request_id]=result
                    return result
                self.stage='submitted'
                if params.get('text')=='/goal resume':
                    home=self.target.get('orca_home') or str(self.root/'old')
                    if self.goal_menu:
                        self.stage='goal-menu'
                        if self.goal_menu=='manual-pause':
                            self.goals[home].update(status='paused',updated_at_ms=99)
                    else:
                        self.goals[home]['status']='active'
            elif 'text' in params:self.pending=params['text']
            elif params.get('enter'):
                if self.stage=='goal-menu':
                    self.menu_confirms+=1
                    home=self.target.get('orca_home') or str(self.root/'old')
                    self.goals[home]['status']='active'
                    self.stage='submitted'
                elif self.pending=='/quit':self.stage='quit'
                elif self.pending=='/status':self.stage='status'
                elif '$env:CODEX_HOME=' in self.pending:self.stage='launched'
            result={'send':{'accepted':True}}
            if request_id:self.request_results[request_id]=result
            return result
        raise AssertionError(method)


class OrcaRecovery(unittest.TestCase):
    def test_stalled_windows_quit_corroborates_the_disagreeing_terminal_views(self):
        from unittest.mock import Mock

        stop=dict(terminal='pane',incarnation='inc',turn='old')
        original=dict(stop,id='chat',turn_id='old')
        operation=dict(updated_at=100,metadata={'session':'chat','terminal':'pane'})
        footer=['Token usage: total=123','To continue this session, run:',
            'codex resume chat','Or run codex resume and select Chat.']
        screen={'source':'screen','tail':footer+['PS C:\\repo> codex resume','PS C:\\repo>']}
        terminal={'executionHostId':'local','lastOutputAt':100200}
        evidence={'ptyId':'pane','ptyIncarnationId':'inc','capturedAgeMs':200,
            'reason':'windows_ssh_foreground_unavailable'}
        native={'source':'screen','tail':footer}
        agent={'status':'idle','isRunningAgent':True}
        def call(method,params):
            self.assertEqual(params['expectedIncarnationId'],'inc')
            if method=='terminal.read':return {'terminal':screen if params.get('screen') else native}
            if method=='terminal.show':return {'terminal':terminal}
            if method=='terminal.agentStatus':return {'agentStatus':agent}
            if method=='terminal.inspectProcess':return {'process':{'foregroundProcess':'codex',
                'foregroundExitWatched':True,'foregroundProcessEvidence':evidence}}
            self.fail(method)
        rpc=Mock();rpc.call.side_effect=call
        adapter=module.OrcaAdapter(object(),rpc)
        adapter.verify_source_stop=Mock();adapter.get=Mock(return_value=original)
        process={'pid':123,'started':116_444_736_900_000_000}
        journal=Mock()
        with patch.object(module.time,'time',return_value=150), \
                patch.object(module,'find_shutdown_process',return_value=process), \
                patch.object(module,'terminate_shutdown_process',return_value=True) as terminate:
            for obj,key,value in ((terminal,'lastOutputAt',99999),(terminal,'executionHostId','remote'),
                    (native,'tail',footer+['new output']),(screen,'draft','unsubmitted'),
                    (original,'turn_id','another-turn')):
                with self.subTest(key=key),patch.dict(obj,{key:value}):
                    self.assertFalse(adapter.close_stalled_quit(original,stop,operation,journal))
            terminate.assert_not_called()
            with patch.dict(screen,{'tail':footer+['PS C:\\repo> unrelated command']}), \
                    patch.dict(agent,{'status':'working'}):
                self.assertFalse(adapter.close_stalled_quit(original,stop,operation,journal))
            with patch.dict(screen,{'tail':footer+['PS C:\\repo> codex resume']}), \
                    patch.dict(agent,{'status':'working'}):
                self.assertTrue(adapter.close_stalled_quit(original,stop,operation,journal))
            terminate.assert_called_once_with(process)
            self.assertEqual(journal.call_args.args[1]['shutdown_process'],process)

    def test_windows_stale_foreground_needs_verified_exit_of_recorded_process(self):
        from unittest.mock import Mock

        rpc=Mock()
        def call(method,params):
            if method=='terminal.read':return {'terminal':{'source':'screen',
                'tail':['codex resume chat','PS C:\\repo>']}}
            if method=='terminal.inspectProcess':return {'process':{'foregroundProcess':'codex',
                'childProcessEvidence':'children','foregroundExitWatched':True,
                'foregroundProcessEvidence':{'reason':'windows_ssh_foreground_unavailable'}}}
            if method=='terminal.isRunningAgent':return {'isRunningAgent':True}
            if method=='terminal.wait':raise module.RpcError('timeout','Terminal is still open')
            self.fail(method)
        rpc.call.side_effect=call
        adapter=module.OrcaAdapter(object(),rpc)
        clock=itertools.count()
        receipt={'pid':123,'started':456}
        with patch.object(module.time,'sleep'),patch.object(module.time,'monotonic',side_effect=clock.__next__), \
                patch.object(module,'shutdown_process_exited',return_value=False) as exited:
            with self.assertRaises(module.OrcaExitUnverified):
                adapter.wait_for_shell_exit('pane','inc','chat',timeout=3,shutdown_process=receipt)
            exited.return_value=True
            self.assertEqual(adapter.wait_for_shell_exit('pane','inc','chat',timeout=3,shutdown_process=receipt),'shell')

    def test_stale_resume_echo_requires_an_independent_empty_shell(self):
        from unittest.mock import Mock

        footer=['Token usage: total=123','To continue this session, run:',
            'codex resume chat','Or run codex resume and select Chat.']
        rendered={'source':'screen','tail':footer+['PS C:\\repo> codex resume']}
        native={'source':'screen','tail':footer+['PS C:\\repo>']}
        agent={'isRunningAgent':False}
        shell={'foregroundProcess':'powershell.exe','childProcessEvidence':'children',
            'foregroundProcessEvidence':{'reason':'windows_ssh_foreground_unavailable'}}
        def call(method,params):
            self.assertEqual(params['expectedIncarnationId'],'inc')
            if method=='terminal.read':return {'terminal':rendered if params.get('screen') else native}
            if method=='terminal.inspectProcess':return {'process':shell}
            if method=='terminal.isRunningAgent':return agent
            if method=='terminal.wait':raise module.RpcError('timeout','Terminal stays open')
            self.fail(method)
        rpc=Mock();rpc.call.side_effect=call
        adapter=module.OrcaAdapter(object(),rpc)
        receipt={'pid':123,'started':456}
        with patch.object(module.time,'sleep'),patch.object(module.time,'monotonic',side_effect=itertools.count().__next__), \
                patch.object(module,'shutdown_process_exited',return_value=True) as exited:
            for obj,key,value in ((rendered,'draft','user input'),(native,'tail',rendered['tail']),
                    (agent,'isRunningAgent',True),(shell,'foregroundProcess','codex.exe')):
                with self.subTest(key=key),patch.dict(obj,{key:value}),self.assertRaises(module.OrcaExitUnverified):
                    adapter.wait_for_shell_exit('pane','inc','chat',timeout=2,shutdown_process=receipt)
            exited.return_value=False
            with self.assertRaises(module.OrcaExitUnverified):
                adapter.wait_for_shell_exit('pane','inc','chat',timeout=2,shutdown_process=receipt)
            exited.return_value=True
            self.assertEqual(adapter.wait_for_shell_exit('pane','inc','chat',timeout=2,shutdown_process=receipt),'shell')

    def test_quit_waits_for_the_composer_without_recording_a_write(self):
        from unittest.mock import Mock

        rpc=Mock()
        rpc.call.return_value={'terminal':{'source':'screen',
            'tail':['\u203a Ask Codex','Resume paused goal?','enter select · esc back']}}
        adapter=module.OrcaAdapter(object(),rpc)
        adapter.verify_source_stop=Mock()
        original={'id':'chat','terminal':'pane','incarnation':'inc'}
        journal=Mock()
        with self.assertRaises(module.OrcaHandoffPending):
            adapter.quit_source(original,original,{},journal)
        rpc.call.assert_called_once_with('terminal.read',{'terminal':'pane',
            'expectedIncarnationId':'inc','screen':True,'limit':2500})
        journal.assert_not_called()

    def test_stalled_quit_closes_only_the_proven_original_process_once(self):
        sid='chat'
        stop={'terminal':'pane','incarnation':'inc'}
        original=dict(stop,id=sid)
        operation={'updated_at':100,'metadata':{'session':sid,'terminal':'pane'}}
        footer={'source':'screen','tail':['Token usage: total=123','To continue this session, run:',
            'codex resume chat','Or run codex resume and select Chat.']}
        evidence={'ptyId':'pane','ptyIncarnationId':'inc','capturedAgeMs':0}
        observed={'foregroundProcess':'codex','foregroundExitWatched':True,'foregroundProcessEvidence':evidence}
        native={'status':'idle','isRunningAgent':True}
        replies={'terminal.read':{'terminal':footer},'terminal.inspectProcess':{'process':observed},
            'terminal.agentStatus':{'agentStatus':native}}
        class Rpc:
            def call(self,method,params):
                assert params['expectedIncarnationId']=='inc'
                return replies[method]
        process={'pid':123,'started':116_444_736_900_000_000}
        from unittest.mock import Mock

        with tempfile.TemporaryDirectory() as folder, patch.object(module,'LOCALDATA',pathlib.Path(folder)), \
                patch.object(module.time,'time',return_value=150), \
                patch.object(module,'find_shutdown_process',return_value=process) as find, \
                patch.object(module,'terminate_shutdown_process',return_value=True) as terminate:
            a=module.OrcaAdapter(object(),Rpc())
            a.verify_source_stop=Mock()
            def journal(phase,metadata):
                self.assertEqual(phase,'quit-codex')
                operation['metadata']=metadata
                terminate.assert_not_called()
            for group,key,bad in ((footer,'draft','typing'),(footer,'tail',footer['tail']+['unrelated output']),
                    (evidence,'ptyIncarnationId','different'),(native,'status','working'),
                    (process,'started',116_444_737_100_000_000)):
                with self.subTest(key=key,bad=bad),patch.dict(group,{key:bad}):
                    self.assertFalse(a.close_stalled_quit(original,stop,operation,journal))
            find.return_value=None  # E.g. a child process or multiple owners.
            self.assertFalse(a.close_stalled_quit(original,stop,operation,journal))
            find.return_value=process
            a.verify_source_stop.side_effect=RuntimeError('The user changed the turn')
            with self.assertRaises(RuntimeError):a.close_stalled_quit(original,stop,operation,journal)
            terminate.assert_not_called()
            a.verify_source_stop.side_effect=None
            self.assertTrue(a.close_stalled_quit(original,stop,operation,journal))
            self.assertFalse(a.close_stalled_quit(original,stop,operation,journal))
            terminate.assert_called_once_with(process)

    def run_case(self, *, error='quota', outcome='running', goal=False, auto_goal=False,
            custom_shell=False, direct_pane=False, native_profile=True,
            post_policy_mismatch=False,missing_fresh_context=False,workspace_policy=None,
            post_context_changes=None,interrupt_goal=None,status_required=False,
            crash_after_continue_accept=False,auto_goal_completed=False,stale_provider_identity=False,
            goal_menu=None,crash_after_menu_enter=False,delayed_quit=False):
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);f=NativeFixture(root,error=error,outcome=outcome,goal=goal,
                auto_goal=auto_goal,custom_shell=custom_shell,direct_pane=direct_pane,
                post_policy_mismatch=post_policy_mismatch,missing_fresh_context=missing_fresh_context,
                post_context_changes=post_context_changes,interrupt_goal=interrupt_goal,
                status_required=status_required,auto_goal_completed=auto_goal_completed,
                stale_provider_identity=stale_provider_identity,goal_menu=goal_menu)
            if workspace_policy is not None:
                f.original.update(sandbox_policy={'type':'workspace-write',**workspace_policy},
                    permission_profile=None,active_permission_profile=None)
                (root/'new/config.toml').write_text(
                    'sandbox_mode = "workspace-write"\n[sandbox_workspace_write]\n'
                    'network_access = true\nwritable_roots = ["C:/destination-extra"]\n'
                    'exclude_tmpdir_env_var = false\nexclude_slash_tmp = false\n',encoding='utf-8')
            if not native_profile:f.target={'key':'old'}
            clock=itertools.count()
            with contextlib.ExitStack() as stack:
                for name,value in [('LOCALDATA',root),('identity',lambda *_:{'key':'new' if native_profile else 'old'}),
                    ('protected_json',lambda *_:{}),('inherit_project_trust',lambda *_:None),
                    ('read_transcript',f.transcript),('read_goal',f.read_goal),('transfer_goal',f.transfer_goal),
                    ('database_connection',f.database),('codex_binary',lambda:'C:/codex.exe')]:
                    stack.enter_context(patch.object(module,name,value))
                stack.enter_context(patch.object(module.time,'sleep',lambda *_:None))
                stack.enter_context(patch.object(module.time,'monotonic',lambda:next(clock)))
                a=module.OrcaAdapter(object(),f);a.get=f.get;phases=[];events=[]
                operation={}
                crash=[crash_after_continue_accept]
                if crash_after_menu_enter:
                    native_call=f.call
                    def lose_menu_ack(method,params=None,**kwargs):
                        was_goal_menu=f.stage=='goal-menu'
                        result=native_call(method,params,**kwargs)
                        if was_goal_menu and method=='terminal.send' and params.get('enter'):
                            raise module.RpcError('uncertain','Lost confirmation acknowledgement')
                        return result
                    f.call=lose_menu_ack
                def journal(phase,data):
                    if phase=='continuation-accepted' and crash[0]:
                        crash[0]=False
                        raise RuntimeError('simulated monitor stop after an accepted continuation')
                    phases.append(phase);events.append((phase,data))
                    operation.update(phase=phase,metadata=data)
                    if phase=='orca-recovery-context':operation['orca_recovery_context']=data['context']
                    if phase=='orca-stop-confirmed':operation.setdefault('orca_stop_receipts',{})[data['session']]=data
                    if phase=='orca-exit-confirmed':operation.setdefault('orca_exit_receipts',{})[data['session']]=data
                    if phase in ('resume-process','resume-process-created'):
                        operation.setdefault('orca_target_panes',{})[data['session']]={
                            'target':data.get('target','new'),'terminal':data.get('terminal','pane'),
                            'incarnation':data.get('incarnation','inc'), 'pty_id':data.get('pty_id','pty')}
                    if phase=='orca-destination-verified':operation.setdefault('orca_destination_goals',{})[data['session']]=data['goal']
                target=dict(f.target,label='new-label')
                expect_failure=(outcome in ('missing','failed','rejected') or post_policy_mismatch
                    or missing_fresh_context or post_context_changes or interrupt_goal=='manual'
                    or crash_after_continue_accept or crash_after_menu_enter
                    or goal_menu in ('wrong-goal','leave-paused','manual-pause'))
                if delayed_quit:
                    with patch.object(a,'wait_for_shell_exit',side_effect=module.OrcaExitUnverified(
                            'PowerShell was slow to settle')), self.assertRaises(module.OrcaExitUnverified):
                        a.rotate(['chat'],target,journal)
                    self.assertEqual(operation['phase'],'quit-codex')
                    self.assertEqual(f.stage,'quit')
                    self.assertEqual(f.submissions,0)
                    stack.enter_context(patch.object(module.time,'monotonic',lambda:next(clock)/10))
                    self.assertTrue(a.reconcile_handoff(operation,target,journal))
                    self.assertEqual(phases.count('quit-codex'),1)
                    self.assertEqual(phases.count('session-recovered'),1)
                elif interrupt_goal:
                    with self.assertRaises(module.OrcaHandoffPending):a.rotate(['chat'],target,journal)
                    self.assertEqual(f.read_goal(f.original['home'],'chat')['status'],'active')
                    self.assertFalse(any(m=='terminal.send' and p.get('interrupt') for m,p in f.calls))
                    operation={'phase':'orca-awaiting-turn','metadata':{'session':'chat'},
                        'orca_recovery_context':{'chat':f.original}}
                    if interrupt_goal=='manual':
                        f.settled_status='interrupted'
                        f.goals[f.original['home']].update(status='paused',updated_at_ms=99)
                        with self.assertRaises(module.OrcaHandoffSuperseded):
                            a.reconcile_handoff(operation,target,journal)
                    else:
                        f.settled_status='idle'
                        self.assertTrue(a.reconcile_handoff(operation,target,journal))
                        stop=next(data for phase,data in reversed(events) if phase=='orca-stop-confirmed')
                        self.assertEqual(stop['pause_receipt'],f.read_goal(f.original['home'],'chat'))
                        self.assertEqual(stop['pause_receipt']['status'],'paused')
                elif expect_failure:
                    with self.assertRaises(RuntimeError):a.rotate(['chat'],target,journal)
                    self.assertNotIn('session-recovered',phases)
                    if crash_after_continue_accept:
                        self.assertEqual(operation['phase'],'send-continuation')
                        with self.assertRaises(RuntimeError):a.reconcile_handoff(operation,target,journal)
                        self.assertEqual(f.submissions,1)
                        self.assertEqual(len(set(f.accepted_prompt_ids)),1)
                    if crash_after_menu_enter:
                        self.assertEqual(operation['phase'],'continuation-accepted')
                        self.assertTrue(operation['metadata']['goal_confirmation_intent'])
                        stack.enter_context(patch.object(module.time,'monotonic',lambda:next(clock)/10))
                        self.assertTrue(a.reconcile_handoff(operation,target,journal))
                else:
                    self.assertEqual(a.rotate(['chat'],target,journal),['chat'])
                    self.assertIn('session-recovered',phases)
                if interrupt_goal=='manual':
                    self.assertNotIn('quit-codex',phases)
                    self.assertEqual(f.submissions,0)
                    self.assertEqual(f.goals[str(root/'old')]['status'],'paused')
                    self.assertNotIn(str(root/'new'),f.goals)
                    self.assertFalse(any(m=='accounts.selectCodexForTarget' for m,_ in f.calls))
                    return
                if direct_pane and outcome not in ('missing','failed','rejected'):
                    created=next(data for phase,data in events if phase=='resume-process-created')
                    self.assertEqual(created.get('pty_id'),'replacement-pty')
                self.assertEqual(f.submissions,0 if auto_goal or auto_goal_completed else 1)
                self.assertEqual(f.menu_confirms,int(goal_menu in ('resume','overlay')))
                if not native_profile:self.assertFalse(any(m.startswith('accounts.') for m,_ in f.calls))
                commands=[p['text'] for m,p in f.calls if m=='terminal.send' and '$env:CODEX_HOME=' in p.get('text','')]
                commands += [p['command'] for m,p in f.calls if m=='terminal.create']
                self.assertEqual(len(commands),1)
                self.assertIn("'chosen-model'",commands[0]);self.assertIn('xhigh',commands[0]);self.assertIn("'--no-daemon'",commands[0])
                if workspace_policy is not None:
                    for field,value in workspace_policy.items():
                        cli_value='[]' if field=='writable_roots' else str(value).lower()
                        self.assertIn("'sandbox_workspace_write."+field+'='+cli_value+"'",commands[0])
                prompts=[p for m,p in f.calls if m=='terminal.send' and p.get('agentPrompt')]
                if prompts:
                    self.assertEqual(prompts[0]['text'],'/goal resume' if goal else 'continue')
                    self.assertTrue(prompts[0]['enter']);self.assertTrue(prompts[0]['requireWriteSettlement'])
                if goal:
                    g=f.goals[str(root/'new')]
                    expected=('existing-goal',1000,100,21) if auto_goal_completed else ('existing-goal',1000,75,20)
                    self.assertEqual((g['goal_id'],g['token_budget'],g['tokens_used'],g['time_used_seconds']),expected)
                    if not expect_failure:self.assertEqual(g['status'],'complete' if auto_goal_completed else 'active')
                if status_required and not auto_goal:
                    status_calls=[p for m,p in f.calls if m=='terminal.send' and p.get('text')=='/status']
                    self.assertEqual(len(status_calls),1)
                    self.assertFalse(status_calls[0].get('agentPrompt'))
                    self.assertTrue(status_calls[0].get('enter'))
                elif status_required:
                    self.assertFalse(any(m=='terminal.send' and p.get('text')=='/status' for m,p in f.calls))
                if auto_goal_completed:
                    self.assertFalse(any(m=='terminal.send' and p.get('text')=='/status' for m,p in f.calls))
                    self.assertFalse(any(p.get('agentPrompt') for m,p in f.calls if m=='terminal.send'))

    def test_quota_error_switches_and_starts_new_turn(self):self.run_case()
    def test_destination_expanded_workspace_config_is_overridden_by_original_policy(self):
        self.run_case(workspace_policy={'network_access':False,'writable_roots':[],
            'exclude_tmpdir_env_var':True,'exclude_slash_tmp':True})
    def test_login_error_switches_and_starts_new_turn(self):self.run_case(error='login')
    def test_fast_completed_turn_is_confirmed(self):self.run_case(outcome='idle')
    def test_accepted_but_missing_turn_is_not_success(self):self.run_case(outcome='missing')
    def test_failed_new_turn_is_not_success(self):self.run_case(outcome='failed')
    def test_rejected_prompt_is_not_success(self):self.run_case(outcome='rejected')
    def test_existing_goal_is_resumed_with_budget_preserved(self):self.run_case(goal=True)
    def test_goal_resume_menu_is_confirmed_in_the_verified_pane(self):
        self.run_case(goal=True,goal_menu='resume')

    def test_restart_during_account_verification_preserves_quota_limited_goal(self):
        from unittest.mock import Mock

        for checkpoint in ('verify-account-intent','verify-account-sent'):
            with self.subTest(checkpoint=checkpoint), tempfile.TemporaryDirectory() as folder:
                root=pathlib.Path(folder)
                f=NativeFixture(root,goal=True)
                a=module.OrcaAdapter(object(),f)
                goal=f.original['_goal']
                stop={'session':'chat','turn':'old-turn','event_pos':10,'status':'failed','pause_receipt':None}
                operation={'phase':checkpoint,'metadata':{'session':'chat','request_id':'previous-write'},
                    'orca_recovery_context':{'chat':f.original},'orca_stop_receipts':{'chat':stop},
                    'orca_target_panes':{'chat':{'terminal':'pane','incarnation':'inc'}}}
                def verify(*_):
                    self.assertTrue(a._status_already_sent)
                    self.assertEqual(a._status_request_id,'previous-write')
                a.verify_destination=Mock(side_effect=verify)
                a.continue_destination=Mock()
                with patch.object(module,'read_transcript',f.transcript),patch.object(module,'read_goal',f.read_goal):
                    self.assertTrue(a.reconcile_handoff(operation,f.target,Mock()))
                    self.assertEqual(a.continue_destination.call_args.args[-2],goal)
                    a.continue_destination.reset_mock()
                    f.goals[f.original['home']]['status']='paused'
                    with self.assertRaises(module.OrcaHandoffSuperseded):
                        a.reconcile_handoff(operation,f.target,Mock())
                    a.continue_destination.assert_not_called()
    def test_goal_resume_menu_drawn_over_existing_transcript_is_confirmed(self):
        self.run_case(goal=True,goal_menu='overlay')
    def test_delayed_quit_is_reconciled_without_repeating_quit(self):
        self.run_case(goal=True,goal_menu='resume',delayed_quit=True)
    def test_ambiguous_menu_enter_is_reconciled_without_pressing_twice(self):
        self.run_case(goal=True,goal_menu='resume',crash_after_menu_enter=True)
    def test_resume_menu_preserves_other_goals_manual_pauses_and_leave_paused(self):
        for menu in ('wrong-goal','leave-paused','manual-pause'):
            with self.subTest(menu=menu):
                self.run_case(goal=True,goal_menu=menu)
    def test_stale_quota_banner_does_not_override_verified_running_turn(self):
        row={'status':'running','turn_id':'new','_context_turn_id':'new','_started_turn_id':'new',
            '_turn_started_at_ms':2000}
        screen={'source':'screen','tail':["You've hit your usage limit",'• Working (5s • esc to interrupt)']}
        module.screen_quota(row,screen,verified_at=1)
        self.assertEqual(row['status'],'running')
        self.assertNotIn('_screen_quota',row)
        idle_screen=dict(screen,tail=[screen['tail'][0],'› Ask Codex to do anything'])
        working=dict(row,agent_state='working',agent_updated_at=2100)
        module.screen_quota(working,idle_screen,verified_at=1)
        self.assertEqual(working['status'],'running')
        self.assertNotIn('_screen_quota',working)
        stale_hook=dict(row,agent_state='working',agent_updated_at=1900)
        module.screen_quota(stale_hook,idle_screen,verified_at=1)
        self.assertEqual(stale_hook['status'],'failed')
        module.screen_quota(row,idle_screen,verified_at=1)
        self.assertEqual(row['status'],'failed')
        self.assertTrue(row['_screen_quota'])
        native=dict(row,_screen_quota=False)
        module.screen_quota(native,screen,verified_at=1)
        self.assertFalse(native['_screen_quota'])
    def test_destination_verification_never_sends_status_into_a_running_goal_turn(self):
        self.run_case(goal=True,auto_goal=True,status_required=True)
    def test_accepted_continue_is_reconciled_without_sending_twice(self):
        self.run_case(goal=True,outcome='missing',crash_after_continue_accept=True)
    def test_relay_owned_pause_drains_turn_and_resumes_same_goal(self):
        self.run_case(goal=True,interrupt_goal='relay')
    def test_manual_pause_during_handoff_never_quits_or_continues(self):
        self.run_case(goal=True,interrupt_goal='manual')
    def test_goal_automatic_resume_does_not_send_duplicate(self):self.run_case(goal=True,auto_goal=True)
    def test_fast_completed_goal_turn_reconciles_stale_provider_identity_without_continue(self):
        self.run_case(goal=True,auto_goal_completed=True,stale_provider_identity=True)
    def test_fast_completed_turn_with_changed_permissions_never_records_recovery(self):
        self.run_case(outcome='idle',post_policy_mismatch=True)
    def test_fresh_turn_must_preserve_model_effort_and_approval(self):
        for changes in ({'model':'other-model'},{'effort':'low'},
                {'approval_policy':'on-request'}):
            with self.subTest(changes=changes):
                self.run_case(outcome='idle',post_context_changes=changes)
    def test_automatic_goal_with_changed_permissions_never_sends_or_records_success(self):
        self.run_case(goal=True,auto_goal=True,post_policy_mismatch=True)
    def test_new_turn_without_fresh_context_remains_unrecovered(self):
        self.run_case(outcome='idle',missing_fresh_context=True)
    def test_automatic_goal_without_fresh_context_never_sends_or_records_success(self):
        self.run_case(goal=True,auto_goal=True,missing_fresh_context=True)
    def test_exit_footer_with_custom_shell_prompt_launches_resume(self):self.run_case(custom_shell=True)
    def test_root_process_exit_without_shell_prompt_recreates_same_pane_and_continues(self):self.run_case(direct_pane=True)
    def test_same_account_reset_with_no_orca_profile_reuses_exact_current_home(self):self.run_case(native_profile=False)
    def test_exited_same_account_pane_with_no_orca_profile_is_recreated(self):self.run_case(native_profile=False,direct_pane=True)

    def test_unsupported_permission_policies_reject_before_account_or_terminal_mutations(self):
        invalid=[
            lambda f:f.original.update(approval_policy='on-failure'),
            lambda f:f.original.update(approval_policy='untrusted'),
            lambda f:f.original.update(sandbox_policy={'type':'workspace-write',
                'writable_roots':['C:/destination-extra']},permission_profile=None,
                active_permission_profile=None),
            lambda f:f.original.update(sandbox_policy={'type':'workspace-write',
                'network_access':'false'},permission_profile=None,active_permission_profile=None),
            lambda f:f.original.update(sandbox_policy={'type':'workspace-write',
                'custom_restriction':True},permission_profile=None,active_permission_profile=None),
            lambda f:f.original.update(active_permission_profile={'id':'custom-profile'}),
            lambda f:f.original.update(sandbox_policy={'type':'workspace-write'},
                permission_profile={'type':'managed','network':'restricted','file_system':{
                    'type':'restricted','entries':[{'path':{'type':'glob_pattern',
                        'pattern':'**/*.secret'},'access':'deny'}]}},active_permission_profile=None),
        ]
        for mutate in invalid:
            with self.subTest(policy=mutate),tempfile.TemporaryDirectory() as folder:
                root=pathlib.Path(folder);f=NativeFixture(root);mutate(f);trust=[]
                with contextlib.ExitStack() as stack:
                    for name,value in [('LOCALDATA',root),('identity',lambda *_:{'key':'new'}),
                        ('protected_json',lambda *_:{}),('inherit_project_trust',lambda *_:trust.append(True)),
                        ('read_transcript',f.transcript),('read_goal',f.read_goal),
                        ('transfer_goal',f.transfer_goal),('database_connection',f.database),
                        ('codex_binary',lambda:'C:/codex.exe')]:
                        stack.enter_context(patch.object(module,name,value))
                    stack.enter_context(patch.object(module.time,'sleep',lambda *_:None))
                    a=module.OrcaAdapter(object(),f);a.get=f.get
                    with self.assertRaises(RuntimeError):
                        a.rotate(['chat'],dict(f.target,label='new-label'),lambda *_:None)
                self.assertEqual(trust,[])
                self.assertFalse(any(method=='accounts.selectCodexForTarget' for method,_ in f.calls))
                self.assertFalse(any(method=='terminal.send' for method,_ in f.calls))

    def test_fresh_original_permission_change_rejects_before_account_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);f=NativeFixture(root);trust=[];count=[]
            def fresh_get(sid):
                count.append(sid);row=f.get(sid)
                if len(count)==2:row['approval_policy']='on-request'
                return row
            with contextlib.ExitStack() as stack:
                for name,value in [('LOCALDATA',root),('identity',lambda *_:{'key':'new'}),
                    ('protected_json',lambda *_:{}),('inherit_project_trust',lambda *_:trust.append(True)),
                    ('read_transcript',f.transcript),('read_goal',f.read_goal),
                    ('transfer_goal',f.transfer_goal),('database_connection',f.database),
                    ('codex_binary',lambda:'C:/codex.exe')]:
                    stack.enter_context(patch.object(module,name,value))
                a=module.OrcaAdapter(object(),f);a.get=fresh_get
                with self.assertRaises(RuntimeError):
                    a.rotate(['chat'],dict(f.target,label='new-label'),lambda *_:None)
            self.assertEqual(trust,[])
            self.assertFalse(any(method=='accounts.selectCodexForTarget' for method,_ in f.calls))
            self.assertFalse(any(method=='terminal.send' for method,_ in f.calls))

    def test_live_or_unverified_pane_is_never_recreated_from_footer_alone(self):
        class Rpc:
            def call(self,method,params):
                if method=='terminal.wait':return {'wait':{'handle':'pane','condition':'exit','satisfied':False,'status':'running'}}
                raise AssertionError('No create is allowed: '+method)
        a=module.OrcaAdapter(object(),Rpc())
        with self.assertRaisesRegex(RuntimeError,'no longer confirmed exited'):
            a.replace_exited_pane({'id':'chat','worktree':'work','tab_id':'tab','leaf_id':'leaf'},
                {'terminal':'pane','incarnation':'inc'},{'key':'new'},'destination','command',lambda *_:None)

    def test_exact_wrapped_exit_footer_requires_fresh_power_shell_process(self):
        sid='123e4567-e89b-42d3-a456-426614174000'
        screen={'source':'screen','tail':['Token usage: total=123','To continue this session, run codex resume '+sid[:24],sid[24:],'repo ❯']}
        process={'foregroundProcess':'C:/Program Files/PowerShell/7/pwsh.exe','hasChildProcesses':False,
            'foregroundProcessEvidence':{'verdict':'live','ptyId':'pane','ptyIncarnationId':'inc','capturedAgeMs':0}}
        self.assertTrue(module.shell_exit_confirmed(screen,sid,process,'pane','inc'))
        for changes in ({'foregroundProcess':'codex.exe'},{'foregroundProcess':'bash.exe'},
                {'foregroundProcess':None},{'hasChildProcesses':True},{'verdict':'unverifiable'},
                {'foregroundProcessEvidence':dict(process['foregroundProcessEvidence'],ptyIncarnationId='other')},
                {'foregroundProcessEvidence':dict(process['foregroundProcessEvidence'],capturedAgeMs=3000)}):
            self.assertFalse(module.shell_exit_confirmed(screen,sid,dict(process,**changes),'pane','inc'))
        self.assertFalse(module.shell_exit_confirmed(dict(screen,source='stream'),sid,process,'pane','inc'))
        self.assertFalse(module.shell_exit_confirmed(screen,'other-session',process,'pane','inc'))
        self.assertFalse(module.shell_exit_confirmed(dict(screen,draft='user input'),sid,process,'pane','inc'))

    def test_unverifiable_text_write_never_sends_enter_or_replays_text(self):
        class Rpc:
            def __init__(self):self.calls=[]
            def call(self,method,params):
                self.calls.append(params)
                return {'send':{'accepted':True,'writeSettlement':{'outcome':'unverifiable','bytesHandedToTransport':True}}}
        rpc=Rpc();adapter=module.OrcaAdapter(object(),rpc)
        with self.assertRaises(RuntimeError):adapter.submit_local('pane','inc','$env:CODEX_HOME=...')
        self.assertEqual(len(rpc.calls),1)
        self.assertNotIn('enter',rpc.calls[0])

    def test_unavailable_process_observation_preserves_exact_live_shell_prompt_proof(self):
        screen={'source':'screen','tail':['codex resume chat','PS C:\\test>']}
        process={'foregroundProcess':'codex','hasChildProcesses':True,
            'foregroundProcessEvidence':{'verdict':'unverifiable','reason':'process_table_unreadable'}}
        self.assertTrue(module.shell_exit_confirmed(screen,'chat',process,'pane','inc'))
        self.assertFalse(module.shell_exit_confirmed(screen,'chat',
            dict(process,childProcessEvidence='children'),'pane','inc'))
        shell=dict(process,foregroundProcess='powershell.exe',childProcessEvidence='children')
        self.assertTrue(module.shell_exit_confirmed(screen,'chat',shell,'pane','inc',agent_running=False))
        self.assertFalse(module.shell_exit_confirmed(screen,'chat',shell,'pane','inc',agent_running=True))
        self.assertFalse(module.shell_exit_confirmed(dict(screen,tail=['codex resume chat','Ask Codex']), 'chat',process,'pane','inc'))

    def test_explicit_idle_repair_requires_fresh_depleted_quota(self):
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);f=NativeFixture(root);f.original.update(status='idle',error_kind=None)
            class Accounts:
                def find(self,key):return {'key':key}
                def probe(self,*args,**kwargs):return {'valid':True,'five_remaining':80,'weekly_remaining':80}
            with patch.object(module,'LOCALDATA',root):
                a=module.OrcaAdapter(Accounts(),f);a.get=f.get
                with self.assertRaisesRegex(RuntimeError,'freshly verified depleted'):
                    a.rotate(['chat'],f.target,lambda *_:None,repair_depleted_idle=True)
                self.assertFalse(f.calls)

    def test_attested_idle_pane_without_provider_hook_remains_monitored(self):
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);home=root/'home';path=home/'sessions/chat.jsonl';path.parent.mkdir(parents=True);path.write_text('{}');(home/'auth.json').write_text('{}')
            class Rpc:
                incarnation='inc'
                def call(self,method,params=None):
                    if method=='session.tabs.listAll':return {'snapshots':[]}
                    if method=='terminal.list':return {'terminals':[{'handle':'pane','incarnationId':self.incarnation,'connected':True,'title':'Resume','ptyId':'pty','worktreeId':'work'}]}
                    if method=='terminal.read':return {'terminal':{'source':'screen','tail':['Ask Codex to do anything']}}
                    if method=='terminal.agentStatus':return {'agentStatus':{'isRunningAgent':True,'status':'idle'}}
                    raise AssertionError(method)
            rpc=Rpc();info={'id':'chat','path':str(path),'status':'idle','turn_id':'before','model':'chosen','effort':'xhigh'}
            with patch.object(module,'LOCALDATA',root),patch.object(module,'read_transcript',return_value=info),patch.object(module,'read_goal',return_value=None),patch.object(module,'protected_json',return_value={}),patch.object(module,'identity',return_value={'key':'verified'}):
                a=module.OrcaAdapter(object(),rpc);a.bindings={'chat':{'terminal':'pane','incarnation':'inc','home':str(home),'path':str(path),'key':'verified','status_verified':True}}
                self.assertEqual(a.discover()[0]['account_key'],'verified')
                rpc.incarnation='different';self.assertEqual(a.discover(),[])
                rpc.incarnation='inc';a.bindings['chat']['status_verified']=False;self.assertEqual(a.discover(),[])

    def test_bound_transcript_refreshes_permission_profile_and_context_turn_id(self):
        self._bound_transcript_refresh()

    def test_bound_transcript_does_not_erase_a_fresh_limit_banner(self):
        self._bound_transcript_refresh(quota=True)

    def _bound_transcript_refresh(self,quota=False):
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);source_home=root/'source';target_home=root/'target'
            path=source_home/'sessions/chat.jsonl';path.parent.mkdir(parents=True)
            path.write_text('{}',encoding='utf-8')
            (source_home/'auth.json').write_text('{}',encoding='utf-8')
            (target_home/'auth.json').parent.mkdir(parents=True)
            (target_home/'auth.json').write_text('{}',encoding='utf-8')
            stale={'id':'chat','path':str(path),'status':'running','turn_id':'fresh-turn',
                'model':'chosen','effort':'xhigh','approval_policy':'never',
                'sandbox_policy':{'type':'danger-full-access'},
                'permission_profile':{'type':'disabled'},
                'active_permission_profile':{'id':':danger-full-access'},
                '_context_turn_id':'old-turn'}
            fresh=dict(stale,sandbox_policy={'type':'workspace-write'},
                permission_profile={'type':'managed','current':'profile'},
                active_permission_profile={'id':':workspace'},
                _context_turn_id='fresh-turn')
            class Rpc:
                def call(self,method,params=None):
                    if method=='session.tabs.listAll':return {'snapshots':[{'worktree':'work','tabs':[{
                        'id':'tab','ptyId':'pty','title':'Chat','agentStatus':{
                            'agentType':'codex','state':'idle','providerSession':{
                                'id':'chat','transcriptPath':str(path)}}}]}]}
                    if method=='terminal.list':return {'terminals':[{'handle':'pane','incarnationId':'inc',
                        'connected':True,'ptyId':'pty','worktreeId':'work','tabId':'tab'}]}
                    if method=='terminal.read':return {'terminal':{'source':'screen','tail':["You've hit your usage limit"] if quota else ['Ask Codex']}}
                    raise AssertionError(method)
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(module,'LOCALDATA',root))
                stack.enter_context(patch.object(module,'read_transcript',side_effect=[stale,fresh]))
                stack.enter_context(patch.object(module,'read_goal',return_value=None))
                stack.enter_context(patch.object(module,'protected_json',return_value={}))
                stack.enter_context(patch.object(module,'identity',side_effect=[{'key':'old'},{'key':'new'}]))
                adapter=module.OrcaAdapter(object(),Rpc())
                adapter.bindings={'chat':{'terminal':'pane','incarnation':'inc','home':str(target_home),
                    'path':str(path),'source_path':str(path),'key':'new','status_verified':True}}
                row=adapter.discover()[0]
            self.assertEqual(row['permission_profile'],fresh['permission_profile'])
            self.assertEqual(row['active_permission_profile'],fresh['active_permission_profile'])
            self.assertEqual(row['_context_turn_id'],'fresh-turn')
            if quota:
                self.assertEqual(row['status'],'failed');self.assertEqual(row['error_kind'],'quota')
                self.assertTrue(row['_screen_quota'])

    def test_idle_tui_requires_fresh_empty_prompt_without_running_indicator(self):
        idle={'source':'screen','tail':['\u203a Ask Codex to do anything']}
        self.assertTrue(module.idle_tui(idle))
        for changed in ({'source':'stream'},{'draft':'unsent input'},
                {'tail':['\u2022 Working (20s \u2022 esc to interrupt)','\u203a Ask Codex to do anything']},
                {'tail':['\u203a user draft']}):
            self.assertFalse(module.idle_tui(dict(idle,**changed)))
        info={'status':'interrupted','turn_id':'manual','error_kind':'user_interrupt'}
        module.screen_quota(info,{'source':'screen','tail':["You've hit your usage limit"]})
        self.assertEqual(info['status'],'interrupted');self.assertNotIn('_screen_quota',info)

    def test_exact_stopped_turn_and_idle_tui_override_a_stale_working_hook(self):
        self._stale_working_hook()

    def test_new_turn_after_idle_screen_or_before_quit_is_never_quit(self):
        for race_at in (2,3):
            with self.subTest(race_at=race_at):self._stale_working_hook(race_at)

    def _stale_working_hook(self,race_at=None):
        class AtQuit(Exception):pass
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);f=NativeFixture(root);f.original.update(status='running',error_kind=None)
            stopped=[False];calls=[];original_call=f.call
            def call(method,params=None,**kwargs):
                calls.append((method,params))
                if method=='terminal.agentStatus':return {'agentStatus':{'status':'working'}}
                if method=='terminal.read':return {'terminal':{'source':'screen','tail':['\u203a Ask Codex to do anything']}}
                if method=='terminal.send' and params.get('text')=='/quit':raise AtQuit()
                return original_call(method,params,**kwargs)
            reads=[0]
            def transcript(path):
                if stopped[0]:reads[0]+=1
                if race_at is not None and reads[0]>=race_at:
                    return dict(f.original,status='running',turn_id='newer-turn',event_pos=30)
                return dict(f.original,status='idle' if stopped[0] else 'running',event_pos=20 if stopped[0] else 10)
            phases=[];operation={}
            def journal(phase,data):
                phases.append(phase)
                operation.update(phase=phase,metadata=data)
                if phase=='orca-recovery-context':operation['orca_recovery_context']=data['context']
            with contextlib.ExitStack() as stack:
                for name,value in [('LOCALDATA',root),('identity',lambda *_:{'key':'new'}),
                        ('protected_json',lambda *_:{}),('inherit_project_trust',lambda *_:None),
                        ('read_transcript',transcript)]:stack.enter_context(patch.object(module,name,value))
                stack.enter_context(patch.object(module.time,'sleep',lambda *_:None))
                f.call=call;a=module.OrcaAdapter(object(),f);a.get=f.get
                with self.assertRaises(module.OrcaHandoffPending):a.rotate(['chat'],f.target,journal)
                stopped[0]=True
                with self.assertRaises(RuntimeError if race_at else AtQuit):
                    a.reconcile_handoff(operation,f.target,journal)
            self.assertEqual(any(m=='terminal.send' and p.get('text')=='/quit' for m,p in calls),race_at is None)
            self.assertEqual(sum(method=='terminal.send' and bool(params.get('interrupt')) for method,params in calls),0)

    def test_exited_quota_pane_stays_discoverable_but_manual_stop_does_not(self):
        with tempfile.TemporaryDirectory() as folder:
            root=pathlib.Path(folder);home=root/'home';path=home/'sessions/chat.jsonl';path.parent.mkdir(parents=True);path.write_text('{}');(home/'auth.json').write_text('{}')
            class Rpc:
                exited=True
                def call(self,method,params=None):
                    if method=='session.tabs.listAll':return {'snapshots':[]}
                    if method=='terminal.list':return {'terminals':[{'handle':'pane','incarnationId':'inc','connected':False,'ptyId':'pty','worktreeId':'work'}]}
                    if method=='terminal.read':return {'terminal':{'source':'screen','tail':['Token usage: total=123','To continue this session, run:','codex resume chat']}}
                    if method=='terminal.wait':
                        if not self.exited:raise module.RpcError('timeout','timeout')
                        return {'wait':{'handle':'pane','condition':'exit','satisfied':True,'status':'exited'}}
                    raise AssertionError(method)
            rpc=Rpc();info={'id':'chat','path':str(path),'status':'failed','error_kind':'quota','turn_id':'before','model':'chosen','effort':'xhigh'}
            with patch.object(module,'LOCALDATA',root),patch.object(module,'read_transcript',side_effect=lambda *_:dict(info)),patch.object(module,'read_goal',return_value=None),patch.object(module,'protected_json',return_value={}),patch.object(module,'identity',return_value={'key':'verified'}):
                a=module.OrcaAdapter(object(),rpc);a.bindings={'chat':{'terminal':'pane','incarnation':'inc','home':str(home),'path':str(path),'key':'verified','status_verified':True}}
                row=a.discover()[0];self.assertTrue(row['_exited_pane']);self.assertEqual(row['error_kind'],'quota')
                rpc.exited=False;self.assertEqual(a.discover(),[])
                rpc.exited=True;info.update(status='interrupted',error_kind='user_interrupt');self.assertEqual(a.discover(),[])


if __name__=='__main__':unittest.main()
