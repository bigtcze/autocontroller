"""Offline tests for the Engram policy and lifecycle; upstream binary not mocked as real."""
import hashlib
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import controller_db as cdb
import controller_worker  # noqa: E402
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import storage
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import memory as m

class FakeBackend:
    def __init__(self): self.rows={}; self.next=1
    def save(self, project,key,title,entry):
        row=next((v for v in self.rows.values() if v['project']==project and v['topic_key']==key),None)
        ident=row['id'] if row else self.next
        if not row: self.next+=1
        self.rows[ident]={'id':ident,'project':project,'scope':'project','type':m.TYPE,'topic_key':key,'title':title,'content':json.dumps(entry)}
        return ident
    def search(self, project, query, limit=12):
        return [v for v in self.rows.values() if v['project']==project and query.casefold() in (v['title']+' '+v['content']).casefold()][:limit]
    def get(self, project, ident):
        v=self.rows[ident]
        if v['project']!=project: raise ValueError('wrong scope')
        return v,json.loads(v['content'])

def grant(repo='own/alpha', number=1):
    return {'repo':repo,'kind':'issue','number':number,'used':0,'queries':[],'records':0,'feedback':0,'returned':[]}

def lesson(repo='own/alpha',transferable=False):
    return {'title':'Worktree isolation','trigger':'Delegated worktree commands','lesson':'Verify the working directory before modifying files.','proof':'Reproduced wrong checkout writes and verified corrected working directory.','evidence':f'https://github.com/{repo}/pull/1','transferable':transferable}

class PolicyTests(unittest.TestCase):
    def setUp(self): self.b=FakeBackend()
    def test_scope_case_stable_and_distinct(self):
        self.assertEqual(m.scope('OWNER/REPO'),m.scope('owner/repo'))
        self.assertNotEqual(m.scope('one/repo'),m.scope('two/repo'))
    def test_local_private_and_shared_hypothesis(self):
        m.operation(self.b,grant(),'record',lesson())
        self.assertEqual(m.operation(self.b,grant('own/beta'),'search','worktree'),[])
        self.assertEqual(m.operation(self.b,grant(number=2),'search','worktree')[0]['status'],'candidate')
        m.operation(self.b,grant(),'record',lesson(transferable=True))
        hit=m.operation(self.b,grant('own/beta'),'search','worktree')[0]
        self.assertEqual(hit['scope'],'shared'); self.assertEqual(hit['status'],'candidate')
        self.assertNotIn('own/alpha',json.dumps(hit)); self.assertNotIn('proof',hit)
    def test_cross_repo_confirmation_and_retirement(self):
        m.operation(self.b,grant(),'record',lesson(transferable=True))
        g=grant('own/beta',2); hit=m.operation(self.b,g,'search','worktree')[0]
        f={'id':hit['id'],'scope':'shared','result':'confirmed','evidence':'https://github.com/own/beta/pull/2','reason':'Reproduced and verified the remedy independently.'}
        self.assertEqual(m.operation(self.b,g,'feedback',f)['status'],'shared')
        with self.assertRaises(ValueError): m.operation(self.b,g,'feedback',f)
        g3=grant('own/gamma',3); self.assertEqual(m.operation(self.b,g3,'search','worktree')[0]['status'],'shared')
        f.update(result='contradicted',evidence='https://github.com/own/gamma/pull/3')
        self.assertEqual(m.operation(self.b,g3,'feedback',f)['status'],'retired')
        self.assertEqual(m.operation(self.b,grant('own/delta'),'search','worktree'),[])
    def test_same_task_not_independent(self):
        g=grant();m.operation(self.b,g,'record',lesson());hit=m.operation(self.b,g,'search','worktree')[0]
        with self.assertRaises(ValueError):m.operation(self.b,g,'feedback',{'id':hit['id'],'scope':'local','result':'confirmed','evidence':'https://github.com/own/alpha/pull/1','reason':'Confirmed'})
    def test_feedback_requires_returned_id(self):
        hit=m.operation(self.b,grant(),'record',lesson())
        with self.assertRaises(ValueError):m.operation(self.b,grant('own/beta'),'feedback',{'id':hit['id'],'scope':'local','result':'confirmed','evidence':'https://github.com/own/beta/pull/2','reason':'Confirmed'})
    def test_dedup_preserves_status(self):
        a=m.operation(self.b,grant(),'record',lesson()); g=grant(number=2);m.operation(self.b,g,'search','worktree')
        m.operation(self.b,g,'feedback',{'id':a['id'],'scope':'local','result':'confirmed','evidence':'https://github.com/own/alpha/pull/2','reason':'Verified on independent task.'})
        b=m.operation(self.b,grant(number=3),'record',lesson()); self.assertEqual(a['id'],b['id']);self.assertEqual(len(self.b.rows),1)
        self.assertEqual(self.b.get(m.scope('own/alpha'),a['id'])[1]['status'],'confirmed')
    def test_limits_and_no_repeated_result(self):
        for i in range(10):
            row=lesson();row['lesson']+=str(i);m.operation(self.b,grant(number=i+1),'record',row)
        g=grant(number=20); a=m.operation(self.b,g,'search','worktree'); self.assertLessEqual(len(a),3);self.assertLessEqual(len(json.dumps(a).encode())+1,750)
        self.assertEqual(m.operation(self.b,g,'search','worktree'),[])
        b=m.operation(self.b,g,'search','delegated'); self.assertFalse({x['id'] for x in a}&{x['id'] for x in b})
        for q in ['Verify','commands','modifying','working','files','directory','isolation','more']:
            m.operation(self.b,g,'search',q)
        self.assertLessEqual(g['used'],2000);self.assertLessEqual(len(g['queries']),8)
    def test_reject_sensitive_or_non_owned(self):
        for changes in [{'lesson':'password=secret'},{'evidence':'https://github.com/other/repo/pull/1'},{'lesson':'alpha only','transferable':True},{'proof':''}]:
            data=lesson();data.update(changes)
            with self.assertRaises(ValueError):m.operation(self.b,grant(),'record',data)
        self.assertEqual(self.b.rows,{})
    def test_grant_resume_preserves_budget_and_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)/'state';pdir=state/'projects'/'alpha'
            cdb.register_project(state,'alpha','own/alpha',Path(tmp)/'alpha')
            token=m.grant(state,pdir,'own/alpha','issue',1,False)
            g=cdb.read_memory_grant(state,'alpha');g['used']=321;cdb.seed_memory_grant(state,'alpha',g)
            self.assertEqual(token,m.grant(state,pdir,'own/alpha','issue',1,True));self.assertEqual(cdb.read_memory_grant(state,'alpha')['used'],321)
            with self.assertRaises(m.MemoryError):m.grant(state,pdir,'own/alpha','issue',2,True)
            self.assertNotEqual(token,m.grant(state,pdir,'own/alpha','issue',1,False))

def isolate_install_root(test, tmp):
    """Point memory.ROOT (the install root for transition and lock checks) at a temp dir, never the checkout."""
    patcher=patch.object(m,'ROOT',Path(tmp)/'install');Path(tmp, 'install').mkdir(exist_ok=True)
    patcher.start();test.addCleanup(patcher.stop)

PINNED_BYTES=b'pinned-engram-3.9.0'
PINNED_SHA=hashlib.sha256(PINNED_BYTES).hexdigest()

class FakeBundle:
    """Stand-in for managed_runtime (its own lane): a pinned lock, a bundle binary that can be missing, and install()."""
    class ManagedRuntimeError(RuntimeError): pass
    def __init__(self, path, *, present=True, install=None):
        self.path=path; self.present=present
        self.install=Mock(side_effect=install)
    def binary(self, component, root=None, *, verify=False):
        if component!='engram' or not self.present: raise self.ManagedRuntimeError('bundle binary missing')
        return self.path
    def load_lock(self, root=None):
        return {'components':{'engram':{'version':'3.9.0','tag':'v3.9.0','binary_sha256':PINNED_SHA}}}

def pinned_bundle(test, path, **kwargs):
    """Route `import managed_runtime` inside memory.py to a FakeBundle for the duration of the test."""
    import types
    bundle=FakeBundle(path,**kwargs)
    module=types.ModuleType('managed_runtime')
    module.ManagedRuntimeError=FakeBundle.ManagedRuntimeError
    module.binary=bundle.binary; module.load_lock=bundle.load_lock; module.install=bundle.install
    patcher=patch.dict(sys.modules,{'managed_runtime':module});patcher.start();test.addCleanup(patcher.stop)
    return bundle

class OperationalCounterTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        isolate_install_root(self,self.tmp.name)
        self.state=Path(self.tmp.name)/'state';self.root=self.state/'memory';self.root.mkdir(parents=True)
        cdb.ensure_db(self.state/storage.DB_NAME)
    def test_counters_round_trip_and_prom_textfile_is_generated_from_totals(self):
        m.update_metrics(self.root,{'search_total':2,'context_bytes_total':10})
        m.update_metrics(self.root,{'search_total':1,'record_total':1})
        self.assertEqual(cdb.read_memory_counters(self.state),{'search_total':3,'context_bytes_total':10,'record_total':1})
        prom=(self.root/'memory-operations.prom').read_text()
        self.assertIn('autocontroller_memory_search_total 3\n',prom)
        self.assertIn('autocontroller_memory_record_total 1\n',prom)
        self.assertFalse((self.root/'metrics.json').exists())

class RuntimeCounterGateTests(unittest.TestCase):
    """Engram startup before activation (candidate mode, updater health check) must neither fail nor write controller.db."""
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp(prefix='runtime-counters-'));self.addCleanup(lambda:__import__('shutil').rmtree(self.tmp,ignore_errors=True))
        self.state=self.tmp/'state';self.install=self.tmp/'install';self.install.mkdir()
        self.sock_dir=self.tmp/'sock';self.sock_dir.mkdir(mode=0o700)
        for target in (patch.object(m,'socket_path',return_value=self.sock_dir/'engram.sock'),patch.object(m,'ROOT',self.install)):
            target.start();self.addCleanup(target.stop)
        self.r=m.Runtime(self.state);self.addCleanup(self.r.close)
        folder=self.r.root/'gen-0123456789abcdef';folder.mkdir(mode=0o700);(folder/'engram').write_bytes(PINNED_BYTES);(folder/'data').mkdir()
        c=sqlite3.connect(folder/'data/engram.db')
        try:c.execute('CREATE TABLE knowledge (v TEXT)');c.commit()
        finally:c.close()
        m.atomic(self.r.active,{'generation':folder.name,'version':'v3.9.0'})
        self.bundle=pinned_bundle(self,self.install/'missing-engram',present=False)
    def startup_with_upgrade_unavailable(self):
        # The pinned bundle is missing and the active generation is the pinned version: it still starts; the bundle failure records upgrade_failure_total.
        with patch.object(self.r,'start_process',return_value={'version':'3.9.0'}),patch.object(self.r.api,'health',return_value={'version':'3.9.0'}):
            self.r.startup()
    def assert_nothing_recorded(self):
        self.assertFalse((self.r.root/'memory-operations.prom').exists(),'no textfile is generated without controller.db')
    def test_startup_without_database_is_not_failed_and_creates_nothing(self):
        self.assertFalse((self.state/storage.DB_NAME).exists())
        self.startup_with_upgrade_unavailable()
        self.assertFalse((self.state/storage.DB_NAME).exists(),'startup never creates controller.db')
        self.assertEqual(self.r.current().name,'gen-0123456789abcdef','the existing generation stays active')
        self.assert_nothing_recorded()
    def test_startup_with_transition_pending_is_not_failed_and_writes_no_counters(self):
        cdb.ensure_db(self.state/storage.DB_NAME)
        (self.install/'updates').mkdir();(self.install/'updates'/'transition.json').write_text('{}')
        self.startup_with_upgrade_unavailable()
        self.assertEqual(cdb.read_memory_counters(self.state,{}),{},'no counter row is written while a transition is pending')
        self.assert_nothing_recorded()

# Lifecycle tests inject upstream transport/start behavior and real local files.
class SocketDirectoryTests(unittest.TestCase):
    def test_socket_location_independent_of_home_and_environment(self):
        with patch.dict(os.environ,{'XDG_RUNTIME_DIR':'/untrusted','ENGRAM_SOCKET':'/untrusted/override.sock'}):
            expected=Path('/run/user')/str(os.getuid())/'autocontroller-memory/engram.sock'
            self.assertEqual(m.socket_path(),expected)
            with tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(m.Runtime(tmp).sock,expected)

    def test_ancestor_group_write_is_refused(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            parent=Path(tmp)/'shared';parent.mkdir(mode=0o700);parent.chmod(0o770)
            leaf=parent/'private';leaf.mkdir(mode=0o700)
            with self.assertRaisesRegex(m.MemoryError,'Unsafe writable Engram socket ancestor'):
                m.validate_socket_directory(leaf/'engram.sock')
            parent.chmod(0o750)
            m.validate_socket_directory(leaf/'engram.sock')

    def test_private_leaf_and_no_symlinks(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            leaf=Path(tmp)/'private';leaf.mkdir(mode=0o700)
            m.validate_socket_directory(leaf/'engram.sock')
            leaf.chmod(0o755)
            with self.assertRaisesRegex(m.MemoryError,'mode 0700'):
                m.validate_socket_directory(leaf/'engram.sock')
            leaf.chmod(0o700); link=Path(tmp)/'link';link.symlink_to(leaf,target_is_directory=True)
            with self.assertRaisesRegex(m.MemoryError,'Unsafe Engram socket directory'):
                m.validate_socket_directory(link/'engram.sock')

class RecordingStop:
    """Stop event for recovery waits: records each requested delay and returns at once (no real sleep)."""
    def __init__(self): self.delays=[]
    def is_set(self): return False
    def wait(self, timeout=None): self.delays.append(timeout); return False

class GatedStop(RecordingStop):
    """Holds the recovery wait until the test releases it, so another caller can be observed waiting."""
    def __init__(self): super().__init__(); self.entered=threading.Event(); self.released=threading.Event()
    def wait(self, timeout=None):
        self.delays.append(timeout); self.entered.set(); self.released.wait(5); return False

def running_process(alive=True):
    # An int pid so the health record serializes; the record stores the pid and start ticks, never the process.
    return Mock(pid=os.getpid(),**{'poll.return_value': None if alive else 1})

class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        isolate_install_root(self,self.tmp.name)
        cdb.ensure_db(Path(self.tmp.name)/storage.DB_NAME)  # production activates controller.db before startup
        # Never touch the real /run/user/<uid> socket: it may belong to the
        # production Engram. Use a private 0700 directory instead.
        self.sock_dir=Path(tempfile.mkdtemp(prefix='engram-test-'));self.sock_dir.chmod(0o700)
        self.addCleanup(lambda:__import__('shutil').rmtree(self.sock_dir,ignore_errors=True))
        self.sock_patch=patch.object(m,'socket_path',return_value=self.sock_dir/'engram.sock')
        self.sock_patch.start();self.addCleanup(self.sock_patch.stop)
        self.r=m.Runtime(Path(self.tmp.name))
        self.assertNotIn('/run/user',str(self.r.sock))
        self.addCleanup(self.r.close)
        self.bundle_path=Path(self.tmp.name)/'bundle'/'engram';self.bundle_path.parent.mkdir()
        self.bundle_path.write_bytes(PINNED_BYTES)
        self.bundle=pinned_bundle(self,self.bundle_path)
    def create_db_on_start(self,folder):
        """Fake functional start for a fresh data directory: creates the store and reports the pinned version."""
        c=sqlite3.connect(folder/'data/engram.db')
        try:c.execute('CREATE TABLE IF NOT EXISTS knowledge (v TEXT)');c.commit()
        finally:c.close()
        return {'version':'3.9.0'}
    def old(self,version='v3.1.0',binary=b'old'):
        p=self.r.root/'gen-0123456789abcdef';p.mkdir();(p/'engram').write_bytes(binary);(p/'data').mkdir()
        c=sqlite3.connect(p/'data/engram.db')
        try:c.execute('CREATE TABLE knowledge (v TEXT)');c.execute("INSERT INTO knowledge VALUES ('lesson')");c.commit()
        finally:c.close()
        m.atomic(self.r.active,{'generation':p.name,'version':version});return p
    def test_upgrade_candidate_copy_then_atomic_commit(self):
        old=self.old();
        def start(folder):
            self.assertTrue(old.exists());self.assertEqual(self.r.current(),old)
            c=sqlite3.connect(folder/'data/engram.db')
            try:self.assertEqual(c.execute('SELECT v FROM knowledge').fetchone(),('lesson',))
            finally:c.close()
            return {'version':'3.9.0'}
        with patch.object(self.r,'start_process',side_effect=start):new=self.r.stage(old,self.bundle_path)
        self.assertEqual(self.r.current(),new);self.assertFalse(old.exists())
        self.assertEqual((new/'engram').read_bytes(),PINNED_BYTES)
    def test_stage_refuses_a_bundle_whose_copy_does_not_match_the_pinned_sha(self):
        old=self.old()
        self.bundle_path.write_bytes(b'tampered-after-verify')
        with patch.object(self.r,'start_process') as start:
            with self.assertRaises(m.MemoryError):self.r.stage(old,self.bundle_path)
        start.assert_not_called()
        self.assertEqual(self.r.current(),old);self.assertEqual(list(self.r.root.glob('gen-*')),[old])
    def test_failed_migration_preserves_old_database(self):
        old=self.old()
        def broken(folder):
            (folder/'data/engram.db').write_bytes(b'broken');raise m.MemoryError('failed migration')
        with patch.object(self.r,'start_process',side_effect=broken):
            with self.assertRaises(m.MemoryError):self.r.stage(old,self.bundle_path)
        c=sqlite3.connect(old/'data/engram.db')
        try:self.assertEqual(c.execute('SELECT v FROM knowledge').fetchone(),('lesson',))
        finally:c.close()
        self.assertEqual(self.r.current(),old)
    def test_missing_active_database_fails_closed(self):
        old=self.old();(old/'data/engram.db').unlink()
        with self.assertRaises(m.MemoryError): self.r.current()
    def test_counter_busy_error_is_logged_and_never_raised(self):
        with patch.object(m,'update_metrics',side_effect=storage.StorageBusy('busy')),self.assertLogs('autocontroller.memory',level='ERROR'):
            self.r.count({'upgrade_success_total':1})
    def test_runtime_failure_marker_blocks_even_if_process_alive(self):
        self.r.proc=Mock();self.r.proc.poll.return_value=None; self.r.failed.touch()
        with self.assertRaises(m.MemoryError):self.r.check()
        self.r.proc=None
    def test_transient_failure_is_verified_by_safe_probe_without_restart(self):
        """Both the health path (full=False) and the functional-probe path (full=True) recover, with no restart."""
        # A first-try functional probe that succeeds records running with ok (no recovery involved).
        with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'probe',return_value={'status':'ok'}):
            self.assertTrue(self.r.verify(RecordingStop(),full=True))
        doc=m.read_health(self.r.health)
        self.assertEqual((doc['phase'],doc['probe']['result']),('running','ok'))
        for full,failing in ((False,'health'),(True,'probe')):
            with self.subTest(full=full):
                stop=RecordingStop()
                unavailable=m.Unavailable('Engram GET /%s unavailable (TimeoutError: timed out)'%failing)
                # The first check fails once with Unavailable; the retry (the safe probe) succeeds.
                with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'health',side_effect=unavailable if not full else None) as health,patch.object(self.r.api,'probe',side_effect=[unavailable,{'status':'ok'}] if full else None,return_value={'status':'ok'}) as probe,patch.object(self.r,'start_process') as start:
                    self.assertTrue(self.r.verify(stop,full=full))
                self.assertEqual(stop.delays,[5]);start.assert_not_called()
                if full: self.assertEqual(probe.call_count,2,'the functional probe fails once, then the retry probe succeeds')
                else: self.assertEqual((health.call_count,probe.call_count),(1,1),'health fails, then the retry is the safe probe')
                self.assertEqual((m.read_health(self.r.health)['phase'],m.read_health(self.r.health)['probe']['result']),('running','ok'))
    def test_persistent_failure_uses_three_attempts_then_fails_closed_and_sticks(self):
        attempts=[]
        class TimedOut:
            def __init__(self,*_a,**_k): pass
            def request(self,method,path,*_a,**_k): attempts.append(path); raise TimeoutError('timed out')
            def close(self): pass
        snapshots=[]
        class SnapshotOnWait(RecordingStop):
            # Captures the record during each retry wait: the phase written before attempt N is the retrying state.
            def wait(self,timeout=None):
                snapshots.append(m.read_health(self.snap_path)); return super().wait(timeout)
        stop=SnapshotOnWait(); stop.snap_path=self.r.health
        with patch.object(self.r,'proc',running_process()),patch.object(m,'UnixHTTP',TimedOut),self.assertLogs('autocontroller.memory',level='WARNING') as logs:
            with self.assertRaisesRegex(m.MemoryError,'not verified: TimeoutError: timed out'):self.r.verify(stop)
            self.assertEqual([s['retry'] for s in snapshots],[{'attempt':1,'attempts':3},{'attempt':2,'attempts':3}],
                             'each retry wait follows a retrying record for its attempt')
            self.assertEqual(snapshots[-1]['probe']['result'],'failed','the failed retry probe is recorded')
            self.assertEqual(len(attempts),3);self.assertEqual(stop.delays,[5,5])
            self.assertEqual(self.r.failed.read_text(),'','exhaustion records an untagged marker')
            self.assertIn('TimeoutError: timed out',' '.join(logs.output))
            doc=m.read_health(self.r.health)
            self.assertEqual((doc['phase'],doc['probe']['result'],doc['last_failure']['kind']),('failed','failed','transient'))
            # The exhausted budget is sticky: another gate caller fails at once and gets no second budget.
            with self.assertRaises(m.MemoryError):self.r.verify(stop)
        self.assertEqual(len(attempts),3);self.assertEqual(stop.delays,[5,5])
    def test_communication_failure_message_names_exception_type_without_request_data(self):
        """Socket resets/timeouts and 5xx statuses are Unavailable (transient); a 4xx refusal, an invalid JSON 200 body and an oversized 200 body are plain MemoryError (integrity, fail closed)."""
        class Refusing:
            def __init__(self,exc): self.exc=exc
            def __call__(self,*_a,**_k): return self
            def request(self,*_a,**_k): raise self.exc
            def close(self): pass
        with patch.object(m,'UnixHTTP',Refusing(ConnectionResetError('reset\nby peer'))):
            with self.assertRaises(m.Unavailable) as caught:self.r.api.request('POST','/observations',{'content':'secret-body'},q='secret-query')
        self.assertEqual(str(caught.exception),'Engram POST /observations unavailable (ConnectionResetError: reset by peer)')
        class Status:
            def __init__(self,status,body=b'{}'): self.status,self.body=status,body
            def __call__(self,*_a,**_k): return self
            def request(self,*_a,**_k): pass
            def getresponse(self): return Mock(status=self.status,read=lambda _n:self.body)
            def close(self): pass
        with patch.object(m,'UnixHTTP',Status(503)):
            with self.assertRaisesRegex(m.Unavailable,'HTTP 503'):self.r.api.request('GET','/health')
        with patch.object(m,'UnixHTTP',Status(409)):  # a deliberate refusal (ownership/isolation conflict): never transient
            with self.assertRaises(m.MemoryError) as refused:self.r.api.request('POST','/sessions',{'id':'x'})
        self.assertNotIsInstance(refused.exception,m.Unavailable)
        self.assertEqual(str(refused.exception),'Engram POST /sessions: HTTP 409')
        with patch.object(m,'UnixHTTP',Status(200,b'not json')):  # a 200 with an unparseable body: the server answered
            with self.assertRaises(m.MemoryError) as bad_json:self.r.api.request('GET','/health')
        self.assertNotIsInstance(bad_json.exception,m.Unavailable)
        with patch.object(m,'UnixHTTP',Status(200,b'0'*2_000_001)):  # a 200 over the 2_000_000-byte limit (read caps at 2_000_001)
            with self.assertRaises(m.MemoryError) as too_big:self.r.api.request('GET','/health')
        self.assertNotIsInstance(too_big.exception,m.Unavailable)
        self.assertEqual(str(too_big.exception),'Engram GET /health: response too large')
    def test_adapter_transient_marker_is_verified_then_cleared(self):
        self.r.failed.write_text(m.TRANSIENT);stop=RecordingStop()
        with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'probe',return_value={}) as probe,self.assertLogs('autocontroller.memory',level='WARNING') as logs:
            self.assertTrue(self.r.verify(stop))
        probe.assert_called_once_with();self.assertEqual(stop.delays,[5]);self.assertFalse(self.r.failed.exists())
        self.assertIn('adapter recorded a transient Engram communication failure',' '.join(logs.output))
        doc=m.read_health(self.r.health)
        self.assertEqual((doc['phase'],doc['probe']['result']),('running','ok'),'a recovered marker is verified by a passing probe')
    def test_untagged_marker_written_during_recovery_survives_a_successful_probe(self):
        """The adapter races the controller's recovery: its integrity marker lands during the successful retry. It must survive."""
        stop=RecordingStop()
        def probe_then_adapter_writes(*_a,**_k):
            self.r.failed.write_text('')  # memory.cli records an integrity failure while the controller recovers
            return {'status':'ok'}
        with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'health',side_effect=m.Unavailable('Engram GET /health unavailable (TimeoutError: timed out)')),patch.object(self.r.api,'probe',side_effect=probe_then_adapter_writes):
            with self.assertRaises(m.MemoryError):self.r.verify(stop)
        self.assertTrue(self.r.failed.exists(),'an untagged integrity marker is never removed by recovery')
        self.assertEqual(self.r.failed.read_text(),'')
        self.assertTrue(self.r.exhausted,'the controller fails closed for this process')
    def test_untagged_marker_is_never_recovered(self):
        """An integrity/ownership marker (empty or from main()/exhaustion) fails at once: no wait, no probe, marker kept."""
        self.r.failed.write_text('');stop=RecordingStop()
        with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'probe') as probe,patch.object(self.r.api,'health') as health:
            with self.assertRaises(m.MemoryError):self.r.verify(stop)
        probe.assert_not_called();health.assert_not_called();self.assertEqual(stop.delays,[]);self.assertTrue(self.r.failed.exists())
    def test_integrity_error_on_first_check_or_retry_is_not_retried(self):
        """A plain MemoryError (scope/identity/ack/probe mismatch) is not transient: the first check fails at once; on a retry it ends recovery."""
        stop=RecordingStop()
        with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'health',side_effect=m.MemoryError('Engram returned an unexpected observation scope')),patch.object(self.r.api,'probe') as probe:
            with self.assertRaisesRegex(m.MemoryError,'unexpected observation scope'):self.r.verify(stop)
        probe.assert_not_called();self.assertEqual(stop.delays,[])
        doc=m.read_health(self.r.health)
        self.assertEqual((doc['phase'],doc['last_failure']['kind']),('failed','startup'))  # first failure before any running phase; a non-full check writes no probe
        # A transient tag on disk must not mask the integrity failure that a retry then reports: the marker is truncated.
        self.r.failed.write_text(m.TRANSIENT)
        with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'probe',side_effect=m.MemoryError('Engram write/search probe failed')) as probe:
            with self.assertRaises(m.MemoryError):self.r.verify(RecordingStop())
        self.assertEqual(probe.call_count,1,'a non-transient retry result is not retried')
        self.assertEqual(self.r.failed.read_text(),'','the integrity failure overwrites the transient tag with an untagged marker')
        # After a running phase, the same integrity class is recorded as non-transient.
        self.r.record('running',probe='ok')
        with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'health',side_effect=m.MemoryError('Engram returned an unexpected observation scope')):
            with self.assertRaises(m.MemoryError):self.r.verify(RecordingStop())
        self.assertEqual(m.read_health(self.r.health)['last_failure']['kind'],'non-transient')
    def test_dead_process_fails_at_once_without_waiting(self):
        stop=RecordingStop()
        with patch.object(self.r,'proc',running_process(alive=False)),patch.object(self.r.api,'probe') as probe:
            with self.assertRaises(m.MemoryError):self.r.verify(stop)
        probe.assert_not_called();self.assertEqual(stop.delays,[])
    def test_stop_during_recovery_abandons_without_recording_failure(self):
        class StopDuringWait(RecordingStop):
            def wait(self,timeout=None): self.delays.append(timeout); return True
        stop=StopDuringWait()
        with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'health',side_effect=m.Unavailable('Engram unhealthy')),patch.object(self.r.api,'probe') as probe:
            self.assertFalse(self.r.verify(stop))
        probe.assert_not_called();self.assertEqual(stop.delays,[5]);self.assertFalse(self.r.failed.exists())
        doc=m.read_health(self.r.health)
        self.assertEqual((doc['phase'],doc['retry']),('retrying',{'attempt':1,'attempts':3}),'the stop leaves the attempt-1 retry state, never failed')
    def test_admission_waits_while_another_verification_runs_then_proceeds(self):
        gated=GatedStop();results={}
        class LockSignal:
            """Wraps the real lock; signals just before acquiring, so the test knows the caller has reached the gate."""
            def __init__(self,lock): self.lock=lock; self.at_gate=threading.Event()
            def __enter__(self): self.at_gate.set(); self.lock.acquire(); return self
            def __exit__(self,*exc): self.lock.release()
        signal=LockSignal(self.r.lock)
        def gate(name,stop):
            results[name]=self.r.verify(stop)
        with patch.object(self.r,'proc',running_process()),patch.object(self.r.api,'health',side_effect=[m.Unavailable('Engram GET /health unavailable (TimeoutError: timed out)'),{'status':'ok'}]) as health,patch.object(self.r.api,'probe',return_value={}):
            first=threading.Thread(target=gate,args=('first',gated));first.start()
            self.assertTrue(gated.entered.wait(5),'the first verification never reached its recovery wait')
            # `first` already holds the real lock. Only the second caller goes through the signalling wrapper, which
            # acquires the same real lock, so it signals before it can pass the gate.
            self.r.lock=signal
            second=threading.Thread(target=gate,args=('second',RecordingStop()));second.start()
            self.assertTrue(signal.at_gate.wait(5),'the second caller never reached the admission gate')
            self.assertEqual(health.call_count,1,'no second check runs while the first verification holds the lock')
            self.assertNotIn('second',results,'a second admission must wait while a verification is in progress')
            gated.released.set()
            first.join(5);second.join(5)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(results,{'first':True,'second':True});self.assertEqual(health.call_count,2)
    def test_corrupt_db_no_reinitialization(self):
        old=self.old(version='v3.9.0');(old/'data/engram.db').write_bytes(b'corrupted')
        with patch.object(self.r,'stage') as stage,patch.object(self.r,'start_process') as start:
            with self.assertRaises(m.MemoryError):self.r.startup()
            stage.assert_not_called();start.assert_not_called()
    def test_first_install_from_pinned_bundle(self):
        seen_at_start=[]
        def start_and_snapshot(folder):
            seen_at_start.append(m.read_health(self.r.health).get('phase'))  # the record while Engram is starting
            return self.create_db_on_start(folder)
        with patch.object(self.r,'start_process',side_effect=start_and_snapshot),patch.object(self.r.api,'health',return_value={'version':'3.9.0'}):
            self.r.startup()
        self.assertTrue(seen_at_start and set(seen_at_start)=={'starting'},'every Engram start follows a starting record: %r'%seen_at_start)
        self.assertEqual(self.r.current().name[:4],'gen-')
        self.assertEqual((self.r.current()/'engram').read_bytes(),PINNED_BYTES)
        self.assertEqual(json.loads(self.r.active.read_text()),{'generation':self.r.current().name,'version':'v3.9.0'})
        self.assertEqual(cdb.read_memory_counters(self.tmp.name,{}).get('upgrade_success_total'),1)
        self.bundle.install.assert_not_called()
        doc=m.read_health(self.r.health)
        self.assertEqual((doc['phase'],doc['probe']['result']),('running','ok'),'a successful startup records running with ok')
    def test_same_version_with_matching_binary_does_not_restage(self):
        old=self.old(version='v3.9.0',binary=PINNED_BYTES)
        with patch.object(self.r,'stage') as stage,patch.object(self.r,'start_process',return_value={'version':'3.9.0'}) as start,patch.object(self.r.api,'health',return_value={'version':'3.9.0'}):
            self.r.startup()
        stage.assert_not_called();start.assert_called_once_with(old)
    def test_tampered_generation_binary_is_restaged_from_pinned_bundle(self):
        old=self.old(version='v3.9.0',binary=b'tampered')
        def start(folder):
            self.assertEqual((folder/'engram').read_bytes(),PINNED_BYTES)
            return {'version':'3.9.0'}
        with patch.object(self.r,'start_process',side_effect=start),patch.object(self.r.api,'health',return_value={'version':'3.9.0'}):
            self.r.startup()
        self.assertNotEqual(self.r.current(),old)
        self.assertFalse(old.exists())
        self.assertEqual((self.r.current()/'engram').read_bytes(),PINNED_BYTES)
    def test_upgrade_from_older_version_copies_data_and_counts_success(self):
        old=self.old(version='v3.1.0')
        with patch.object(self.r,'start_process',side_effect=lambda folder:{'version':'3.9.0'}),patch.object(self.r.api,'health',return_value={'version':'3.9.0'}):
            self.r.startup()
        self.assertEqual(json.loads(self.r.active.read_text())['version'],'v3.9.0')
        self.assertFalse(old.exists())
        self.assertEqual(cdb.read_memory_counters(self.tmp.name,{}).get('upgrade_success_total'),1)
        self.assertNotIn('upgrade_failure_total',cdb.read_memory_counters(self.tmp.name,{}))
    def test_failed_candidate_keeps_old_generation_and_counts_failure(self):
        old=self.old(version='v3.1.0')
        with patch.object(self.r,'start_process',side_effect=[m.MemoryError('candidate failed'),{'version':'3.1.0'}]),patch.object(self.r.api,'health',return_value={'version':'3.1.0'}):
            self.r.startup()
        self.assertEqual(self.r.current(),old)
        self.assertEqual(json.loads(self.r.active.read_text())['version'],'v3.1.0')
        self.assertEqual(cdb.read_memory_counters(self.tmp.name,{}).get('upgrade_failure_total'),1)
        self.assertNotIn('upgrade_success_total',cdb.read_memory_counters(self.tmp.name,{}))
    def test_newer_active_version_is_refused(self):
        old=self.old(version='v3.10.0',binary=PINNED_BYTES)
        with patch.object(self.r,'stage') as stage,patch.object(self.r,'start_process') as start:
            with self.assertRaisesRegex(m.MemoryError,'newer than the pinned runtime'):self.r.startup()
        stage.assert_not_called();start.assert_not_called()
        self.assertEqual(self.r.current(),old)
    def test_bundle_missing_with_matching_generation_still_starts(self):
        self.bundle.present=False
        old=self.old(version='v3.9.0',binary=PINNED_BYTES)
        with patch.object(self.r,'start_process',return_value={'version':'3.9.0'}) as start,patch.object(self.r.api,'health',return_value={'version':'3.9.0'}):
            self.r.startup()
        start.assert_called_once_with(old)
        self.assertEqual(cdb.read_memory_counters(self.tmp.name,{}).get('upgrade_failure_total'),1)
    def test_bundle_missing_without_generation_fails_closed(self):
        self.bundle.present=False
        with patch.object(self.r,'start_process') as start:
            with self.assertRaisesRegex(m.MemoryError,'No usable Engram installation'):self.r.startup()
        start.assert_not_called()
    def test_bundle_missing_install_called_once_then_succeeds(self):
        self.bundle.present=False
        def install(root=None,components=None,**_):
            self.assertEqual(components,('engram',))
            self.bundle.present=True
        self.bundle.install.side_effect=install
        with patch.object(self.r,'start_process',side_effect=lambda folder:self.create_db_on_start(folder)),patch.object(self.r.api,'health',return_value={'version':'3.9.0'}),self.assertLogs('autocontroller.memory',level='INFO') as logs:
            self.r.startup()
        self.bundle.install.assert_called_once()
        self.assertEqual((self.r.current()/'engram').read_bytes(),PINNED_BYTES)
        self.assertTrue(any('installing the pinned component' in line for line in logs.output))
    def test_install_raises_existing_matching_generation_still_starts(self):
        self.bundle.present=False
        self.bundle.install.side_effect=RuntimeError('network down')
        old=self.old(version='v3.9.0',binary=PINNED_BYTES)
        with patch.object(self.r,'start_process',return_value={'version':'3.9.0'}) as start,patch.object(self.r.api,'health',return_value={'version':'3.9.0'}):
            self.r.startup()
        self.bundle.install.assert_called_once()
        start.assert_called_once_with(old)
        self.assertEqual(cdb.read_memory_counters(self.tmp.name,{}).get('upgrade_failure_total'),1)

class HealthRecordTests(unittest.TestCase):
    """The persistent health record: phases, kept historical failure, and never a raised write error."""
    setUp=RuntimeTests.setUp  # same private socket, controller.db and pinned bundle fixtures; no RuntimeTests rerun
    def test_phases_and_failure_history_are_recorded_without_secrets(self):
        self.r.record('starting')
        self.assertEqual(m.read_health(self.r.health)['phase'],'starting')
        proc=Mock(pid=os.getpid(),**{'poll.return_value':None})
        with patch.object(self.r,'proc',proc):
            self.r.record('running',probe='ok')
        doc=m.read_health(self.r.health)
        self.assertEqual((doc['phase'],doc['probe']['result']),('running','ok'))
        self.assertEqual(doc['controller']['pid'],os.getpid())
        self.assertEqual(doc['engram']['pid'],os.getpid())
        self.assertIsNone(doc['last_failure'])
        self.r.phase='starting'
        self.r.record('failed',failure=m.Unavailable('Engram GET /health unavailable (TimeoutError: timed out)'))
        self.assertEqual(m.read_health(self.r.health)['last_failure']['kind'],'startup')
        self.r.phase='running'; self.r.record('retrying',failure=m.Unavailable('Engram GET /health unavailable'))
        self.assertEqual(m.read_health(self.r.health)['last_failure']['kind'],'transient')
        # A later start keeps the historical failure while the phase changes.
        self.r.phase='starting'; self.r.record('running',probe='ok')
        doc=m.read_health(self.r.health)
        self.assertEqual((doc['phase'],doc['last_failure']['kind']),('running','transient'))
        self.assertNotIn('observation',self.r.health.read_text().lower())

    def test_health_write_failure_is_logged_and_never_raised(self):
        with patch.object(m,'atomic',side_effect=OSError('disk full')),self.assertLogs('autocontroller.memory',level='ERROR'):
            self.r.record('running',probe='ok')  # must not raise

class ControllerIntegrationTests(unittest.TestCase):
    def test_memory_gate_failure_and_no_iteration(self):
        spec=importlib.util.spec_from_file_location('memory_controller',str(Path(__file__).resolve().parents[1]/'autonomy-controller.py')); mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            runtime=Mock();runtime.verify.side_effect=m.MemoryError('offline');runtime.failed=Path(tmp)/'failure'
            w=controller_worker.ProjectWorker({'name':'alpha','repo':'own/alpha','directory':tmp,'project_owner':'own','project_number':1},{'state_dir':tmp,'wrapper':'/bin/true','opencode':'/bin/true','_memory_runtime':runtime},threading.Event(),threading.Lock())
            with patch.object(w.execution,'ensure_unsafe_group_gone') as guard:
                with self.assertRaises(m.MemoryError):w.one_iteration()
                guard.assert_not_called()
            self.assertTrue(runtime.failed.exists())
class CliGuardInProcessTests(unittest.TestCase):
    """memory.cli() in-process: the token guard is checked around the Engram call, with operation() replaced."""
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.install=Path(self.tmp.name)/'install';self.state=self.install/'state';self.root=self.state/'memory'
        self.root.mkdir(parents=True)
        for target in (patch.object(m,'ROOT',self.install),patch.object(m,'socket_path',return_value=Path(self.tmp.name)/'e.sock')):
            target.start();self.addCleanup(target.stop)
        cdb.register_project(self.state,'alpha','own/alpha',Path(self.tmp.name)/'alpha')
        self.grant=self.state/'projects'/'alpha'/'memory-grant.json'
        self.row={'token':'tok-old','repo':'own/alpha','kind':'issue','number':1,'used':0,'queries':[],'returned':[],'records':0,'feedback':0}
        cdb.seed_memory_grant(self.state,'alpha',self.row)
    def run_cli(self,token='tok-old'):
        import io
        import contextlib
        with patch.object(sys,'argv',['memory.py','--grant',str(self.grant),'--token',token,'search','working directory']),\
             patch.object(sys,'stdin',io.StringIO('')),contextlib.redirect_stdout(io.StringIO()):
            m.cli()
    def test_marker_tag_follows_the_failure_class(self):
        marker=self.root/'failure'
        with patch.object(m,'operation',side_effect=m.Unavailable('Engram POST /observations unavailable (TimeoutError: timed out)')):
            with self.assertRaises(m.Unavailable):self.run_cli()
        self.assertEqual(marker.read_text(),m.TRANSIENT,'a communication failure is tagged transient')
        marker.unlink()
        with patch.object(m,'operation',side_effect=m.MemoryError('Engram returned an unexpected observation scope')):
            with self.assertRaises(m.MemoryError):self.run_cli()
        self.assertEqual(marker.read_text(),'','an integrity failure writes an untagged marker: fail closed')
        # A marker already present refuses before any Engram call, so no later failure can rewrite or untag it.
        with patch.object(m,'operation') as op,self.assertRaisesRegex(m.MemoryError,'Memory blocked'):self.run_cli()
        op.assert_not_called()
    def test_grant_rotated_during_the_engram_call_is_not_overwritten(self):
        fresh={**self.row,'token':'tok-new','used':0}
        def rotate(backend,g,action,arg):
            cdb.seed_memory_grant(self.state,'alpha',fresh)  # the controller rotates the grant mid-call
            return []
        with patch.object(m,'operation',side_effect=rotate):
            self.run_cli()
        self.assertEqual(cdb.read_memory_grant(self.state,'alpha'),fresh,'the rotated row is untouched by the old session')
