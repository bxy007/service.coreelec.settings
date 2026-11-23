"""Regression tests for dbussy PendingCall cancellation, timeout dispatch, and dbus_utils."""
import asyncio
import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest

SETTINGS_ROOT = Path(__file__).resolve().parents[1]
R10_ROOT = SETTINGS_ROOT.parent
DBUSSY_BUILD = (
    R10_ROOT
    / 'CoreELEC/build.CoreELEC-Amlogic-ng.arm-21/build'
    / 'dbussy-691a8a8a1914416b7ea1545fb931d74f2e381f09'
)

SUBPROCESS_HARNESS = r"""
import asyncio
import gc
import json
import os
import resource
import sys
import time
import weakref

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
sys.path.insert(0, sys.argv[1])
import dbussy

mode = sys.argv[2]
address = sys.argv[3]

loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
conn = dbussy.Connection.open(address, private=True)
conn.bus_register()
conn.attach_asyncio(loop)

late_replies = 0

def on_msg(c, message, unused):
    global late_replies
    if dbussy.dbus.dbus_message_get_type(message._dbobj) == dbussy.DBUS.MESSAGE_TYPE_METHOD_CALL:
        member = message.member
        if member == 'FastReply':
            reply = message.new_method_return()
            reply.append_objects('s', 'ok')
            c.send(reply)
            return dbussy.DBUS.HANDLER_RESULT_HANDLED
        if member == 'LateReply':
            async def reply_later():
                global late_replies
                await asyncio.sleep(0.12)
                c.send(message.new_method_return())
                late_replies += 1
            loop.create_task(reply_later())
            return dbussy.DBUS.HANDLER_RESULT_HANDLED
        if member == 'NeverReply':
            return dbussy.DBUS.HANDLER_RESULT_HANDLED
    return dbussy.DBUS.HANDLER_RESULT_NOT_YET_HANDLED

conn.add_filter(on_msg, None)

async def run():
    if mode == 'cancel_loop':
        observed = []
        orig_set_notify = dbussy.PendingCall.set_notify
        def spy_set_notify(self, fn, ud, free=None):
            res = orig_set_notify(self, fn, ud, free)
            if self._wrap_notify is not None:
                observed.append((weakref.ref(self), weakref.ref(self._wrap_notify)))
            return res
        dbussy.PendingCall.set_notify = spy_set_notify

        for _ in range(15):
            msg = dbussy.Message.new_method_call(
                conn.bus_unique_name, '/test', 'org.example.Test', 'LateReply')
            try:
                await asyncio.wait_for(conn.send_await_reply(msg, timeout=1.0), 0.02)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0)
            gc.collect()
            churn = [lambda x=i: x for i in range(1000)]
            assert len(churn) == 1000
        await asyncio.sleep(0.35)
        # Send one normal call to guarantee dispatch runs after all late replies
        ok_msg = dbussy.Message.new_method_call(
            conn.bus_unique_name, '/test', 'org.example.Test', 'FastReply')
        reply = await asyncio.wait_for(conn.send_await_reply(ok_msg, timeout=1.0), 1.0)
        print(json.dumps({
            'ok': reply.expect_return_objects('s')[0],
            'late_replies': late_replies,
            'pending_alive': sum(p() is not None for p, _ in observed),
            'callback_alive': sum(c() is not None for _, c in observed),
            'total_observed': len(observed),
        }), flush=True)

    elif mode == 'timeout_dispatch':
        msg = dbussy.Message.new_method_call(
            conn.bus_unique_name, '/test', 'org.example.Test', 'NeverReply')
        t0 = time.monotonic()
        reply = await asyncio.wait_for(conn.send_await_reply(msg, timeout=0.15), 2.0)
        elapsed = time.monotonic() - t0
        print(json.dumps({
            'type': reply.type,
            'error_name': reply.error_name,
            'elapsed': round(elapsed, 4),
        }), flush=True)

    elif mode == 'del_cleanup':
        for _ in range(10):
            msg = dbussy.Message.new_method_call(
                conn.bus_unique_name, '/test', 'org.example.Test', 'LateReply')
            pending = conn.send_with_reply(msg, timeout=1.0)
            pending.set_notify(lambda p, u: None, None)
            del pending
            gc.collect()
            churn = [lambda x=i: x for i in range(1000)]
            assert len(churn) == 1000
        await asyncio.sleep(0.35)
        ok_msg = dbussy.Message.new_method_call(
            conn.bus_unique_name, '/test', 'org.example.Test', 'FastReply')
        reply = await asyncio.wait_for(conn.send_await_reply(ok_msg, timeout=1.0), 1.0)
        print(json.dumps({
            'ok': reply.expect_return_objects('s')[0],
            'late_replies': late_replies,
        }), flush=True)

    elif mode == 'already_completed':
        msg = dbussy.Message.new_method_call(
            conn.bus_unique_name, '/test', 'org.example.Test', 'FastReply')
        pending = conn.send_with_reply(msg, timeout=1.0)
        await asyncio.sleep(0.15)
        assert pending.completed
        reply = await pending.await_reply()
        print(json.dumps({
            'ok': reply.expect_return_objects('s')[0],
            'wrap_notify_cleared': pending._wrap_notify is None,
        }), flush=True)

    elif mode == 'normal_clears_notify':
        msg = dbussy.Message.new_method_call(
            conn.bus_unique_name, '/test', 'org.example.Test', 'FastReply')
        pending = conn.send_with_reply(msg, timeout=1.0)
        reply = await pending.await_reply()
        print(json.dumps({
            'ok': reply.expect_return_objects('s')[0],
            'wrap_notify_cleared': pending._wrap_notify is None,
            'awaiting_cleared': pending._awaiting is None,
        }), flush=True)

    elif mode == 'reawait_cancelled':
        # Case A: cancelled via wait_for, then awaited again
        msg1 = dbussy.Message.new_method_call(
            conn.bus_unique_name, '/test', 'org.example.Test', 'NeverReply')
        pending1 = conn.send_with_reply(msg1, timeout=1.0)
        try:
            await asyncio.wait_for(pending1.await_reply(), 0.02)
        except asyncio.TimeoutError:
            pass
        reawait_after_timeout = None
        try:
            await asyncio.wait_for(pending1.await_reply(), 0.2)
        except asyncio.InvalidStateError as exc:
            reawait_after_timeout = str(exc)

        # Case B: cancelled explicitly before awaiting
        msg2 = dbussy.Message.new_method_call(
            conn.bus_unique_name, '/test', 'org.example.Test', 'NeverReply')
        pending2 = conn.send_with_reply(msg2, timeout=1.0)
        pending2.cancel()
        reawait_after_cancel = None
        try:
            await asyncio.wait_for(pending2.await_reply(), 0.2)
        except asyncio.InvalidStateError as exc:
            reawait_after_cancel = str(exc)

        print(json.dumps({
            'reawait_after_timeout': reawait_after_timeout,
            'reawait_after_cancel': reawait_after_cancel,
        }), flush=True)

    elif mode == 'concurrent_timeout_remove':
        import threading
        # 1. Exercise real libdbus concurrent worker-thread blocking calls
        #    (which invoke add_timeout/remove_timeout off-loop) alongside async
        #    timeouts firing handle_timeout on the event loop.
        errors = []
        def worker():
            try:
                for _ in range(20):
                    m = dbussy.Message.new_method_call(
                        'org.freedesktop.DBus', '/org/freedesktop/DBus',
                        'org.freedesktop.DBus', 'ListNames')
                    r = conn.send_with_reply_and_block(m, timeout=1.0)
                    assert r.type == dbussy.DBUS.MESSAGE_TYPE_METHOD_RETURN
            except Exception as exc:
                errors.append(repr(exc))
        t = threading.Thread(target=worker)
        t.start()
        for _ in range(5):
            m = dbussy.Message.new_method_call(
                conn.bus_unique_name, '/test', 'org.example.Test', 'NeverReply')
            r = await asyncio.wait_for(conn.send_await_reply(m, timeout=0.05), 1.0)
            assert r.error_name == 'org.freedesktop.DBus.Error.NoReply'
        t.join(timeout=5)
        assert not t.is_alive() and not errors, f'worker errors={errors}'

        # 2. Directly stress the exact P2 race on _loop_attach: background thread calls
        #    remove_timeout while handle_timeout is checking timeout.enabled!
        callbacks = {}
        class FakeConn:
            loop = None
            def set_watch_functions(self, **kw):
                pass
            def set_timeout_functions(self, **kw):
                callbacks.update(kw)

        fake_conn = FakeConn()
        dispatch_calls = [0]
        def fake_dispatch():
            dispatch_calls[0] += 1
            return dbussy.DBUS.DISPATCH_COMPLETE
        dbussy._loop_attach(fake_conn, loop, fake_dispatch)

        loop_exceptions = []
        orig_handler = loop.get_exception_handler()
        def capture_exc(lp, ctx):
            loop_exceptions.append(repr(ctx.get('exception') or ctx.get('message')))
        loop.set_exception_handler(capture_exc)

        rm_threads = []
        handled_count = [0]

        class RacingTimeout:
            def __init__(self, trigger_remove_on_call=0, interval=0.01):
                self._trigger_on = trigger_remove_on_call
                self._enabled_calls = 0
                self._enabled = True
                self.interval = interval
            @property
            def enabled(self):
                self._enabled_calls += 1
                if self._trigger_on and self._enabled_calls == self._trigger_on:
                    # Launch background thread attempting to remove concurrently while
                    # handle_timeout holds timeout_lock; must wait until lock release,
                    # never cause TypeError on due - loop.time().
                    rm = threading.Thread(
                        target=callbacks['remove_function'], args=(self, None))
                    rm_threads.append(rm)
                    rm.start()
                    time.sleep(0.01)
                return self._enabled
            def handle(self):
                handled_count[0] += 1
                callbacks['remove_function'](self, None)

        # Call #1 to enabled happens in add_function; call #2 happens in handle_timeout!
        rt = RacingTimeout(trigger_remove_on_call=2, interval=0.01)
        # Add from background thread to test off-loop thread-safe scheduling too
        adder = threading.Thread(target=callbacks['add_function'], args=(rt, None))
        adder.start()
        adder.join(timeout=2)
        await asyncio.sleep(0.08)
        for rm in rm_threads:
            rm.join(timeout=2)
            assert not rm.is_alive()

        # Also test handle_timeout_toggled (disable -> re-enable, verifies timeout.interval)
        toggled = RacingTimeout(trigger_remove_on_call=0, interval=0.02)
        callbacks['add_function'](toggled, None)
        toggled._enabled = False
        callbacks['toggled_function'](toggled, None)
        toggled._enabled = True
        callbacks['toggled_function'](toggled, None)
        await asyncio.sleep(0.08)

        loop.set_exception_handler(orig_handler)
        print(json.dumps({
            'loop_exceptions': loop_exceptions,
            'handled_count': handled_count[0],
            'dispatch_calls': dispatch_calls[0],
            'race_triggered': len(rm_threads),
        }), flush=True)

loop.run_until_complete(run())
os._exit(0)
"""


class DbussyNativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (DBUSSY_BUILD / 'dbussy.py').is_file():
            raise unittest.SkipTest(f'dbussy build directory not found: {DBUSSY_BUILD}')
        cls._tmpdir = tempfile.TemporaryDirectory(prefix='test-dbussy-')
        addr = 'unix:path=' + cls._tmpdir.name + '/bus'
        daemon_bin = '/usr/bin/dbus-daemon' if Path('/usr/bin/dbus-daemon').exists() else 'dbus-daemon'
        cls._daemon = subprocess.Popen(
            [daemon_bin, '--session', '--nofork', '--nopidfile', '--print-address=1', '--address=' + addr],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        cls._address = cls._daemon.stdout.readline().strip()
        if not cls._address:
            err = cls._daemon.stderr.read()
            cls._daemon.terminate()
            cls._tmpdir.cleanup()
            raise RuntimeError(f'Failed to start dbus-daemon: {err}')

    @classmethod
    def tearDownClass(cls):
        cls._daemon.terminate()
        try:
            cls._daemon.wait(timeout=3)
        except subprocess.TimeoutExpired:
            cls._daemon.kill()
        cls._tmpdir.cleanup()

    def _run_mode(self, mode):
        proc = subprocess.run(
            [sys.executable, '-B', '-c', SUBPROCESS_HARNESS, str(DBUSSY_BUILD), mode, self._address],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f'mode={mode} rc={proc.returncode} stderr={proc.stderr!r}')
        self.assertEqual(proc.stderr.strip(), '', f'unexpected stderr in mode={mode}: {proc.stderr!r}')
        return json.loads(proc.stdout.strip())

    def test_cancelled_send_await_reply_clears_callback_and_survives_late_reply(self):
        data = self._run_mode('cancel_loop')
        self.assertEqual(data['ok'], 'ok')
        self.assertEqual(data['total_observed'], 16)
        self.assertEqual(data['late_replies'], 15)
        self.assertEqual(data['pending_alive'], 0)
        self.assertEqual(data['callback_alive'], 0)

    def test_libdbus_timeout_dispatches_noreply_promptly(self):
        data = self._run_mode('timeout_dispatch')
        self.assertEqual(data['error_name'], 'org.freedesktop.DBus.Error.NoReply')
        self.assertLess(data['elapsed'], 1.0)

    def test_del_cleans_up_unawaited_notify_without_uaf(self):
        data = self._run_mode('del_cleanup')
        self.assertEqual(data['ok'], 'ok')
        self.assertEqual(data['late_replies'], 10)

    def test_already_completed_pending_call_await_reply(self):
        data = self._run_mode('already_completed')
        self.assertEqual(data['ok'], 'ok')
        self.assertTrue(data['wrap_notify_cleared'])

    def test_normal_await_reply_clears_notify(self):
        data = self._run_mode('normal_clears_notify')
        self.assertEqual(data['ok'], 'ok')
        self.assertTrue(data['wrap_notify_cleared'])
        self.assertTrue(data['awaiting_cleared'])

    def test_reawait_cancelled_pending_call_raises_immediately(self):
        data = self._run_mode('reawait_cancelled')
        self.assertIn('cancelled', data['reawait_after_timeout'])
        self.assertIn('cancelled', data['reawait_after_cancel'])

    def test_concurrent_timeout_removal_and_toggled_no_race_or_typeerror(self):
        data = self._run_mode('concurrent_timeout_remove')
        self.assertEqual(data['loop_exceptions'], [])
        self.assertEqual(data['race_triggered'], 1)
        self.assertGreaterEqual(data['handled_count'], 2)
        self.assertGreaterEqual(data['dispatch_calls'], 2)


class DbusUtilsTests(unittest.TestCase):
    def _load_dbus_utils(self):
        fake_dbussy = types.ModuleType('dbussy')
        fake_dbussy.DBUS = types.SimpleNamespace(
            TIMEOUT_USE_DEFAULT=-1,
            SERVICE_DBUS='org.freedesktop.DBus',
            INTERFACE_DBUS='org.freedesktop.DBus',
            NAME_FLAG_DO_NOT_QUEUE=4,
            Signature=str,
        )
        fake_ravel = types.ModuleType('ravel')
        fake_ravel.signal = lambda **kw: (lambda fn: fn)

        class FakeBus:
            def __init__(self):
                self.last_timeout = None
                self.called = []

            def attach_asyncio(self, loop):
                self.loop = loop

            def __getitem__(self, bus_name):
                bus = self
                class BusProxy:
                    def __getitem__(self, path):
                        class ObjProxy:
                            async def get_async_interface(self, iface, timeout=-1):
                                bus.last_timeout = timeout
                                class IfaceProxy:
                                    async def Connect(self):
                                        bus.called.append((bus_name, path, iface, 'Connect'))
                                        return ['done']
                                    async def Hang(self):
                                        await asyncio.Future()
                                return IfaceProxy()
                        return ObjProxy()
                return BusProxy()

        bus_instance = FakeBus()
        fake_ravel.system_bus = lambda: bus_instance

        fake_log = types.ModuleType('log')
        fake_log.log_function = lambda: (lambda fn: fn)

        saved = {name: sys.modules.get(name) for name in ('dbussy', 'ravel', 'log')}
        sys.modules['dbussy'] = fake_dbussy
        sys.modules['ravel'] = fake_ravel
        sys.modules['log'] = fake_log
        try:
            src = SETTINGS_ROOT / 'src/resources/lib/dbus_utils.py'
            spec = importlib.util.spec_from_file_location('dbus_utils_under_test', src)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod, bus_instance
        finally:
            for name, prev in saved.items():
                if prev is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = prev

    def test_call_async_method_passes_timeout_and_run_method_cancels_on_timeout(self):
        mod, fake_bus = self._load_dbus_utils()
        mod.LOOP_THREAD.start()
        try:
            res = mod.run_method('org.bluez', '/dev', 'org.bluez.Device1', 'Connect', timeout=12)
            self.assertEqual(res, 'done')
            self.assertEqual(fake_bus.last_timeout, 12)

            cancelled = {'flag': False}
            orig_run = asyncio.run_coroutine_threadsafe

            class ShortTimeoutFuture:
                def __init__(self, real_fut):
                    self._real = real_fut

                def result(self, timeout=None):
                    return self._real.result(timeout=0.02)

                def cancel(self):
                    cancelled['flag'] = True
                    return self._real.cancel()

            def wrapped_run(coro, loop):
                return ShortTimeoutFuture(orig_run(coro, loop))

            asyncio.run_coroutine_threadsafe = wrapped_run
            try:
                with self.assertRaises(concurrent.futures.TimeoutError):
                    mod.run_method('org.bluez', '/dev', 'org.bluez.Device1', 'Hang')
            finally:
                asyncio.run_coroutine_threadsafe = orig_run
            self.assertTrue(cancelled['flag'])
        finally:
            mod.LOOP_THREAD.stop()
            mod.LOOP.call_soon_threadsafe(mod.LOOP.stop)
            mod.LOOP_THREAD.join(timeout=2)
            mod.LOOP.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
