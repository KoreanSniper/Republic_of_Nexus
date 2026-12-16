"""실제 봇 실행 없이 통합 Tk 런처의 독립 제어와 종료 순서를 검증한다."""

import tkinter as tk
import queue
import threading
import subprocess
import io
import sys
import time
import tempfile
from pathlib import Path
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from launcher import ROOT, source_snapshot
from launcher_window import MAX_LOG_BATCH, MAX_LOG_LINE, MAX_LOG_ROWS, UnifiedLauncher, display_log_lines


class LauncherTests(unittest.TestCase):
    """숨긴 실제 Tk 창과 가짜 자식 프로세스로 실행기를 검사한다."""

    def setUp(self):
        """자동 시작과 파일 감시를 끈 테스트 창을 만든다."""
        self.window = tk.Tk()
        self.window.withdraw()
        self.launcher = UnifiedLauncher(self.window,autostart=False,watch_sources=False)
        self.window.update_idletasks()

    def tearDown(self):
        """대기 중인 Tk 콜백과 테스트 창을 정리한다."""
        for panel in self.launcher.panels.values():
            panel.shutdown.set()
            panel.watch_ack.set()
        try:
            for timer in self.window.tk.call("after","info"):
                self.window.after_cancel(timer)
            self.window.destroy()
        except tk.TclError:
            pass

    def test_tabs_and_entries(self):
        """세 로그 탭과 서로 다른 실행 파일이 준비되는지 확인한다."""
        self.assertEqual(len(self.launcher.tabs.tabs()),3)
        self.assertEqual(self.launcher.panels["Nexus"].entrypoint,ROOT/"main.py")
        self.assertEqual(self.launcher.panels["ORBIT"].entrypoint,ROOT/"orbit_main.py")
        self.assertEqual(self.launcher.panels["DECOY"].entrypoint,ROOT/"decoy_main.py")
        self.assertIsNot(self.launcher.panels["Nexus"].log,self.launcher.panels["ORBIT"].log)
        self.launcher.refresh()
        self.assertEqual(self.launcher.summary.get(),'실행 중 0/3')

    def test_source_watch_separates_decoy(self):
        """디코이 파일 변경이 Nexus·ORBIT 변경으로 잘못 분류되지 않는다."""
        with tempfile.TemporaryDirectory() as folder, patch('launcher.ROOT',Path(folder)):
            root = Path(folder)
            for name in ('main.py','orbit_main.py','decoy_main.py','decoy/bot.py','orbit/bot.py'):
                target = root/name
                target.parent.mkdir(parents=True,exist_ok=True)
                target.write_text('# 테스트 코드',encoding='utf-8')
            self.assertEqual(set(source_snapshot(project='DECOY')),{'decoy_main.py','decoy/bot.py'})
            self.assertEqual(set(source_snapshot(project='Nexus')),{'main.py'})
            self.assertEqual(set(source_snapshot(project='ORBIT')),{'orbit_main.py','orbit/bot.py'})

    def test_default_schedules_both_bots(self):
        """기본 통합 런처가 세 봇의 자동 시작을 각각 예약하는지 검사한다."""
        with patch.object(self.window,"after") as schedule:
            launcher = UnifiedLauncher(self.window,watch_sources=False)
        starts = [call.args[1] for call in schedule.call_args_list if call.args[0]==150]
        self.assertEqual(starts,[panel.start for panel in launcher.panels.values()])

    def test_bulk_controls_and_individual_isolation(self):
        """전체 제어는 세 봇에 전달하고 개별 제어는 다른 패널을 건드리지 않는다."""
        for action in ("start","stop","restart"):
            with ExitStack() as stack:
                calls = [stack.enter_context(patch.object(panel,action)) for panel in self.launcher.panels.values()]
                self.launcher.perform_all(action)
                for call in calls:call.assert_called_once()
        with ExitStack() as stack:
            calls = {name:stack.enter_context(patch.object(panel,"restart")) for name,panel in self.launcher.panels.items()}
            self.launcher.panels['DECOY'].restart()
            calls['DECOY'].assert_called_once()
            calls['Nexus'].assert_not_called()
            calls['ORBIT'].assert_not_called()

    def test_spawn_targets_are_separate_hidden_children(self):
        """각 패널이 다른 진입점으로 독립된 숨김 자식을 실행하는지 검사한다."""
        children = []
        for panel in self.launcher.panels.values():
            process = Mock()
            process.stdout = []
            with patch("launcher_window.subprocess.Popen",return_value=process) as spawn,patch("launcher_window.threading.Thread"):
                panel.spawn()
            arguments = spawn.call_args
            self.assertIn(str(panel.entrypoint),arguments.args[0])
            self.assertIn("--launcher-control",arguments.args[0])
            self.assertIn("creationflags",arguments.kwargs)
            children.append(panel.events.get_nowait()[1])
        self.assertIsNot(children[0],children[1])

    def test_one_bot_crash_does_not_stop_other(self):
        """한 봇이 비정상 종료해도 다른 봇의 실행 상태를 유지한다."""
        nexus,orbit = self.launcher.panels["Nexus"],self.launcher.panels["ORBIT"]
        nexus.process = SimpleNamespace(poll=lambda:1,returncode=1)
        orbit.process = SimpleNamespace(poll=lambda:None,pid=22)
        nexus.drain_events()
        orbit.drain_events()
        self.assertEqual(nexus.status.get(),"비정상 종료")
        self.assertIsNone(orbit.process.poll())
        self.assertFalse(orbit.closing)

    def test_close_waits_for_both_children(self):
        """디코이까지 모든 패널의 종료가 확인돼야 창을 닫는다."""
        nexus,orbit,decoy = self.launcher.panels.values()
        with patch.object(nexus,"close") as first,patch.object(orbit,"close") as second,patch.object(decoy,"close") as third,patch.object(self.window,"destroy") as destroy:
            self.launcher.close()
            first.assert_called_once()
            second.assert_called_once()
            third.assert_called_once()
            nexus.closed,nexus.closing = True,True
            orbit.closing,orbit.busy = True,True
            decoy.closing,decoy.busy = True,True
            self.launcher.refresh()
            destroy.assert_not_called()
            orbit.closed = True
            self.launcher.refresh()
            destroy.assert_not_called()
            decoy.closed = True
            self.launcher.refresh()
            destroy.assert_called_once()

    def test_started_while_closing_is_stopped(self):
        """프로세스 생성 중 창을 닫아도 생성 완료 직후 정상 종료를 요청한다."""
        panel = self.launcher.panels["ORBIT"]
        panel.busy,panel.closing = True,True
        process = SimpleNamespace(pid=42,poll=lambda:None)
        panel.events.put(("started",process))
        with patch.object(panel,"stop") as stop:
            panel.drain_events()
            stop.assert_called_once()

    def test_embedded_close_does_not_destroy_window(self):
        """개별 패널의 종료 완료는 전체 창을 파괴하지 않는다."""
        panel = self.launcher.panels["Nexus"]
        with patch.object(self.window,"destroy") as destroy:
            panel.finish_close()
            self.assertTrue(panel.closed)
            destroy.assert_not_called()

    def test_redaction_and_log_separation(self):
        """로그는 탭별로 분리되고 비밀값 할당 표현은 가려진다."""
        nexus,orbit = self.launcher.panels["Nexus"],self.launcher.panels["ORBIT"]
        nexus.append_log("NEXUS_BOT_TOKEN=가짜_검사값")
        orbit.append_log("ORBIT 테스트 로그")
        self.assertNotIn("가짜_검사값","\n".join(nexus.log.get(0,"end")))
        self.assertNotIn("ORBIT 테스트 로그","\n".join(nexus.log.get(0,"end")))
        self.assertIn("ORBIT 테스트 로그","\n".join(orbit.log.get(0,"end")))

    def test_log_flood_does_not_block_exit_event(self):
        """로그 대기열이 가득 차도 종료 이벤트는 우선 처리한다."""
        panel = self.launcher.panels["Nexus"]
        process = SimpleNamespace(poll=lambda:0)
        panel.process,panel.busy,panel.closing = process,True,True
        for _ in range(panel.log_events.maxsize):
            panel.log_events.put_nowait("많은 로그")
        panel.events.put(("stopped",(process,False)))
        panel.drain_events()
        self.assertTrue(panel.closed)

    def test_blocked_stdin_does_not_block_termination(self):
        """종료 요청 파이프가 막혀도 시간 제한 뒤 terminate를 수행한다."""
        panel = self.launcher.panels["ORBIT"]
        release = threading.Event()
        process = Mock()
        process.stdin.write.side_effect = lambda text:release.wait(2)
        process.wait.side_effect = [subprocess.TimeoutExpired("fake",12),0]
        process.poll.side_effect = [None,0]
        try:
            panel.stop_worker(process,False)
            process.terminate.assert_called_once()
            self.assertEqual(process.wait.call_args_list[0].kwargs["timeout"],12)
            values=[]
            while not panel.events.empty():
                values.append(panel.events.get_nowait())
            self.assertTrue(any(kind=="stopped" for kind,_ in values))
        finally:
            release.set()

    def test_close_deadline_runs_even_if_ui_callback_fails(self):
        """로그 처리 오류 뒤에도 콜백 재예약과 종료 감시가 살아 있는지 확인한다."""
        panel = self.launcher.panels["Nexus"]
        panel.closing,panel.close_deadline = True,0
        with patch.object(panel,"process_events",side_effect=RuntimeError()),patch.object(panel,"force_stop") as force,patch.object(self.window,"after") as after:
            panel.drain_events()
            force.assert_called_once()
            after.assert_called_once_with(100,panel.drain_events)

    def test_stale_stop_event_does_not_clear_new_process(self):
        """예전 종료 작업의 뒤늦은 이벤트가 새 봇을 지우지 않는다."""
        panel = self.launcher.panels["Nexus"]
        old = SimpleNamespace(poll=lambda:0)
        new = SimpleNamespace(poll=lambda:None,pid=42)
        panel.process = new
        panel.events.put(("stopped",(old,True)))
        panel.drain_events()
        self.assertIs(panel.process,new)

    def test_second_close_forces_only_owned_children(self):
        """종료 대기 중 다시 창을 닫으면 패널별 강제 종료를 요청한다."""
        self.launcher.closing = True
        nexus,orbit,decoy = self.launcher.panels.values()
        with patch.object(nexus,"force_stop") as first,patch.object(orbit,"force_stop") as second,patch.object(decoy,"force_stop") as third:
            self.launcher.close()
            first.assert_called_once()
            second.assert_called_once()
            third.assert_called_once()

    def test_force_worker_only_kills_supplied_process(self):
        """시스템 전체 프로세스 이름 대신 이 런처가 보관한 자식만 종료한다."""
        panel = self.launcher.panels["ORBIT"]
        child = Mock()
        child.poll.return_value = None
        panel.force_worker(child)
        child.kill.assert_called_once()
        child.wait.assert_called_once_with(timeout=3)
        self.assertEqual(panel.events.get_nowait(),("stopped",(child,False)))

    def test_unwrapped_log_limits_and_copy(self):
        """대량 출력은 짧은 목록으로 제한하고 선택 로그 복사를 유지한다."""
        panel = self.launcher.panels["Nexus"]
        self.assertIsInstance(panel.log,tk.Listbox)
        for _ in range(60):
            panel.append_log(("긴 로그 "*200+"\n")*30)
        self.assertLessEqual(panel.log.size(),MAX_LOG_ROWS)
        self.assertTrue(all(len(line)<=MAX_LOG_LINE+30 for line in panel.log.get(0,"end")))
        panel.log.selection_set(0)
        panel.copy_logs()
        self.assertEqual(self.window.clipboard_get(),panel.log.get(0))
        panel.clear_logs()
        self.assertEqual(panel.log.size(),0)

    def test_reader_discards_large_line_tail_without_redacting_it(self):
        """긴 줄의 후속 조각은 버리고 작은 크기로만 읽어 다음 로그를 보존한다."""
        panel = self.launcher.panels["Nexus"]
        stream = io.StringIO("TOKEN"*100000+"TAIL_MARKER\nnext line\n")
        process = SimpleNamespace(stdout=stream)
        panel.read_logs(process)
        lines=[]
        while not panel.log_events.empty():
            lines.append(panel.log_events.get_nowait())
        self.assertEqual(len(lines),2)
        self.assertLess(len(lines[0]),MAX_LOG_LINE+30)
        self.assertNotIn("TAIL_MARKER","".join(lines))
        self.assertEqual(lines[-1],"next line")

    def test_change_popup_does_not_grab_input(self):
        """코드 변경 확인 중 다른 창이나 메인 런처 입력을 잠그지 않는다."""
        panel = self.launcher.panels["Nexus"]
        panel.confirm_change(["main.py"])
        self.assertIsNone(self.window.grab_current())
        panel.cancel_change()
        self.assertIsNone(panel.dialog)

    def test_full_log_queue_does_not_prevent_tk_heartbeat(self):
        """가득 찬 두 봇 로그를 처리하는 중에도 Tk 예약 이벤트가 진행된다."""
        beats=[]
        def pulse():
            """화면 갱신과 별개의 주 스레드 이벤트가 처리되는지 기록한다."""
            beats.append(time.monotonic())
            if len(beats)<10:
                self.window.after(1,pulse)
        for panel in self.launcher.panels.values():
            for _ in range(panel.log_events.maxsize):
                panel.log_events.put_nowait("TOKEN"*800)
        self.window.after(1,pulse)
        deadline=time.monotonic()+2
        while len(beats)<10 and time.monotonic()<deadline:
            for panel in self.launcher.panels.values():
                panel.process_events()
            self.window.update()
        self.assertEqual(len(beats),10)

    def test_actual_child_output_flood_remains_responsive(self):
        """실제 테스트 자식의 대량 출력을 읽으면서 Tk 이벤트가 살아 있는지 확인한다."""
        panel = self.launcher.panels["Nexus"]
        executable = str(sys.executable).replace("pythonw.exe","python.exe")
        process = subprocess.Popen([executable,"-u","-c",
            "import sys; sys.stdout.write(('TOKEN'*20000+'\\n')*30); sys.stdout.flush()"],
            stdout=subprocess.PIPE,text=True,encoding="utf-8",
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        reader=threading.Thread(target=panel.read_logs,args=(process,),daemon=True)
        reader.start()
        beats=[]
        def pulse():
            """가짜 봇 출력을 읽는 동안 실제 Tk 예약 콜백을 수행한다."""
            beats.append(time.monotonic())
            if process.poll() is None:
                self.window.after(5,pulse)
        self.window.after(1,pulse)
        try:
            deadline=time.monotonic()+5
            while (process.poll() is None or not beats) and time.monotonic()<deadline:
                panel.process_events()
                self.window.update()
            self.assertTrue(beats)
            process.wait(timeout=2)
            reader.join(timeout=2)
            self.assertFalse(reader.is_alive())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)

    def test_secret_redaction_retains_keys_after_normal_prefixes(self):
        """일반 로그 머리말 뒤의 여러 줄 비밀 할당·인증 정보도 계속 가린다."""
        from util.audit_logs import redact_content
        value = redact_content("INFO: NEXUS_BOT_TOKEN=가짜_민감값\nPASSWORD: 다른_가짜값\nAPI_KEY=\n  줄바꿈_가짜값\n정상 로그\nBot abcdefghijklmnopqrstuvwxyz")
        self.assertNotIn("가짜_민감값", value)
        self.assertNotIn("다른_가짜값", value)
        self.assertNotIn("줄바꿈_가짜값", value)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", value)
        self.assertIn("정상 로그", value)

    def test_long_nonassignment_redaction_does_not_stall(self):
        """키워드만 반복된 긴 문자열의 정규식 역추적이 다시 생기면 시간 제한으로 실패한다."""
        executable = str(sys.executable).replace("pythonw.exe","python.exe")
        result = subprocess.run([executable,"-c",
            "from util.audit_logs import redact_content; s='TOKEN'*20000; assert redact_content(s)==s"],
            cwd=ROOT,capture_output=True,timeout=5,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        self.assertEqual(result.returncode,0)
