"""콘솔 없는 Tk 창에서 봇 프로세스·로그·변경 확인을 관리한다."""

import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from launcher import ENTRYPOINT, ROOT, changed_paths, source_snapshot
from util.audit_logs import redact_content

MAX_LOG_ROWS = 600
MAX_LOG_LINE = 512
MAX_LOG_BATCH = 16
LOG_READ_SIZE = 4096


def display_log_lines(text):
    """긴 원문을 먼저 제한하고 한 번에 표시할 짧은 로그 행만 비밀값을 가린다."""
    text = str(text)[:LOG_READ_SIZE]
    lines = text.splitlines()[:MAX_LOG_BATCH]
    return [redact_content(line)[:MAX_LOG_LINE] + (" … [화면 생략]" if len(line)>MAX_LOG_LINE else "")
            for line in lines] or [""]


class NexusLauncher:
    """Tk 주 스레드와 봇 실행·종료·파일 감시 스레드를 분리한다."""

    def __init__(self, window, name="Nexus", entrypoint=ENTRYPOINT, parent=None, autostart=True, watch_sources=True):
        """실행기 상태와 출력 대기열을 만들고 봇을 자동 시작한다."""
        self.window = window
        self.parent = parent
        self.closed = False
        self.name, self.entrypoint = name, entrypoint
        self.process = None
        self.busy = False
        self.closing = False
        self.dialog = None
        self.pending_change = None
        self.started_at = None
        self.reported_exit = False
        self.events = queue.Queue()
        self.log_events = queue.Queue(maxsize=400)
        self.close_deadline = None
        self.force_requested = threading.Event()
        self.force_started = False
        self.shutdown = threading.Event()
        self.watch_ack = threading.Event()
        self.autoscroll = tk.BooleanVar(value=True)
        self.watch_enabled = tk.BooleanVar(value=True)
        self.status = tk.StringVar(value="준비 중")
        self.details = tk.StringVar(value=f"{name} Discord Bot")
        self.build_window()
        if parent is None:
            window.protocol("WM_DELETE_WINDOW", self.close)
        window.after(100, self.drain_events)
        if watch_sources:
            threading.Thread(target=self.watch_sources, daemon=True).start()
        if autostart:
            window.after(150, self.start)

    def build_window(self):
        """한국어 조작 버튼과 실행 상태·로그 스크롤 영역을 만든다."""
        if self.parent is None:
            self.window.title(f"{self.name} 런처")
            self.window.geometry("980x660")
            self.window.minsize(760, 480)
        style = ttk.Style(self.window)
        style.theme_use("clam")
        style.configure("TFrame", background="#171b24")
        style.configure("TLabel", background="#171b24", foreground="#e7eaf0", font=("맑은 고딕", 10))
        style.configure("Title.TLabel", font=("맑은 고딕", 24, "bold"))
        style.configure("Status.TLabel", foreground="#e5c676", font=("맑은 고딕", 12, "bold"))
        style.configure("TButton", font=("맑은 고딕", 10), padding=(14, 8))
        style.configure("TCheckbutton", background="#171b24", foreground="#e7eaf0")
        style.map("TCheckbutton", background=[("active", "#242b38")], foreground=[("active", "white")])
        frame = ttk.Frame(self.parent if self.parent is not None else self.window, padding=22)
        frame.pack(fill="both", expand=True)
        header = ttk.Frame(frame)
        header.pack(fill="x")
        ttk.Label(header, text=self.name.upper(), style="Title.TLabel").pack(side="left")
        ttk.Label(header, textvariable=self.status, style="Status.TLabel").pack(side="right")
        ttk.Label(frame, textvariable=self.details).pack(anchor="w", pady=(4, 18))
        controls = ttk.Frame(frame)
        controls.pack(fill="x", pady=(0, 14))
        self.start_button = ttk.Button(controls, text="시작", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="정지", command=self.stop)
        self.stop_button.pack(side="left", padx=8)
        self.restart_button = ttk.Button(controls, text="재시작", command=self.restart)
        self.restart_button.pack(side="left")
        self.force_button = ttk.Button(controls,text="강제 종료",command=self.force_stop)
        self.force_button.pack(side="left",padx=8)
        ttk.Button(controls, text="로그 지우기", command=self.clear_logs).pack(side="right")
        options = ttk.Frame(frame)
        options.pack(fill="x", pady=(0, 8))
        ttk.Label(options, text="실행 로그").pack(side="left")
        ttk.Checkbutton(options, text="자동 스크롤", variable=self.autoscroll).pack(side="right")
        ttk.Checkbutton(options, text="코드 변경 감지", variable=self.watch_enabled).pack(side="right", padx=12)
        log_frame = ttk.Frame(frame)
        log_frame.pack(fill="both", expand=True)
        self.log = tk.Listbox(log_frame, background="#0e1219", foreground="#d3dbe8", font=("Consolas", 10),
                              selectmode="extended", exportselection=False, activestyle="none", borderwidth=0,
                              highlightthickness=0)
        scrollbar = ttk.Scrollbar(log_frame, command=self.log.yview)
        horizontal = ttk.Scrollbar(log_frame, orient="horizontal", command=self.log.xview)
        self.log.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        scrollbar.pack(side="right", fill="y")
        horizontal.pack(side="bottom", fill="x")
        self.log.pack(fill="both", expand=True)
        self.log.bind("<Control-c>", self.copy_logs)
        ttk.Label(frame, text="코드 변경은 확인 후 재시작합니다. 창을 닫으면 봇도 종료합니다.").pack(anchor="w", pady=(12, 0))

    def append_log(self, text, tag=None):
        """줄바꿈 재배치 없는 짧은 목록을 일괄 삽입하고 최대 600행만 보관한다."""
        lines = display_log_lines(text)
        first = self.log.size()
        self.log.insert("end", *lines)
        for index, line in enumerate(lines, first):
            color = "#e5c676" if tag == "launcher" else "#ff9b9b" if tag == "error" or "ERROR" in line or "Traceback" in line else None
            if color:
                self.log.itemconfigure(index, foreground=color)
        if self.log.size() > MAX_LOG_ROWS:
            self.log.delete(0, self.log.size()-MAX_LOG_ROWS-1)
        if self.autoscroll.get():
            self.log.see("end")

    def copy_logs(self, event=None):
        """선택한 로그 행을 복사하고 기본 키 처리를 종료한다."""
        selected = self.log.curselection()
        if selected:
            self.window.clipboard_clear()
            self.window.clipboard_append("\n".join(self.log.get(index) for index in selected))
        return "break"

    def clear_logs(self):
        """DB나 파일을 건드리지 않고 창에 표시된 로그만 지운다."""
        self.log.delete(0, "end")

    def read_logs(self, process):
        """봇 출력과 오류를 대기열로 전달하고 과다 출력은 화면 표시만 생략한다."""
        skipped = 0
        continuation = False
        try:
            while not self.shutdown.is_set():
                line = process.stdout.readline(LOG_READ_SIZE)
                if not line:
                    break
                was_continuation = continuation
                continuation = not line.endswith("\n")
                if was_continuation:
                    continue
                try:
                    if self.log_events.full():
                        skipped += 1
                        continue
                    display = display_log_lines(line)[0]
                    if skipped:
                        display = f"[화면 {skipped}줄 생략] " + display
                    self.log_events.put_nowait(display)
                    skipped = 0
                except queue.Full:
                    skipped += 1
        finally:
            process.stdout.close()

    def start(self):
        """다른 봇이 실행 중이면 중복 실행하지 않고 시작 작업을 예약한다."""
        if self.busy or self.closing or self.closed or (self.process and self.process.poll() is None):
            return
        self.busy = True
        self.force_requested.clear()
        self.force_started = False
        self.status.set("시작 중")
        self.update_buttons()
        threading.Thread(target=self.spawn, daemon=True).start()

    def spawn(self):
        """현재 가상환경의 Python으로 콘솔 없는 봇과 제어·로그 파이프를 만든다."""
        try:
            if not self.entrypoint.is_file():
                raise FileNotFoundError(f"{self.entrypoint.name}를 찾을 수 없습니다.")
            executable = Path(sys.executable)
            if executable.name.lower() == "pythonw.exe":
                executable = executable.with_name("python.exe")
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            process = subprocess.Popen([str(executable), "-u", "-X", "utf8", str(self.entrypoint), "--launcher-control"],
                                       cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding="utf-8", errors="replace", bufsize=1, **options)
            if self.force_requested.is_set() or self.closed:
                process.kill()
                process.wait(timeout=3)
                return
            self.events.put(("started", process))
            threading.Thread(target=self.read_logs, args=(process,), daemon=True).start()
        except Exception as error:
            self.events.put(("error", f"봇 시작 실패: {error}"))

    def stop(self, restart=False):
        """정상 종료 완료 후에만 재시작하거나 창을 닫도록 종료 작업을 예약한다."""
        if self.busy:
            return
        if self.process is None or self.process.poll() is not None:
            if self.closing:
                self.finish_close()
            elif restart:
                self.start()
            return
        self.busy = True
        self.status.set("종료 중")
        self.update_buttons()
        self.append_log("[런처] 봇의 정상 종료를 기다리고 있습니다.", "launcher")
        threading.Thread(target=self.stop_worker, args=(self.process, restart), daemon=True).start()

    def stop_worker(self, process, restart):
        """제어 파이프로 종료를 요청하고 응답이 없으면 이 실행기의 자식만 종료한다."""
        def request_stop():
            """응답하지 않는 표준입력 쓰기가 종료 제한 시간을 막지 않게 별도 실행한다."""
            try:
                process.stdin.write("NEXUS_STOP\n")
                process.stdin.flush()
            except (OSError,ValueError):
                pass
        writer = threading.Thread(target=request_stop,daemon=True)
        writer.start()
        try:
            try:
                process.wait(timeout=12)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                if process.poll() is None:
                    self.events.put(("log", "[런처] 정상 종료 대기 시간이 지나 자식 프로세스를 종료합니다."))
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
            if process.poll() is None:
                raise RuntimeError("기존 봇이 종료되지 않아 다음 실행을 중단했습니다.")
            if not writer.is_alive():
                try:
                    process.stdin.close()
                except (OSError,ValueError):
                    pass
            self.events.put(("stopped", (process,restart)))
        except Exception as error:
            self.events.put(("error", f"봇 종료 실패: {error}"))

    def force_stop(self):
        """이 런처가 소유한 현재 자식만 비동기로 강제 종료한다."""
        self.force_requested.set()
        if self.closed or self.force_started:
            return
        self.force_started = True
        process = self.process
        if process is None or process.poll() is not None:
            self.busy = False
            if self.closing:
                self.finish_close()
            else:
                self.force_started = False
                self.status.set("정지됨")
                self.update_buttons()
            return
        self.status.set("강제 종료 중")
        threading.Thread(target=self.force_worker,args=(process,),daemon=True).start()

    def force_worker(self, process):
        """응답 없는 자식에 kill을 보내며 Tk 주 스레드에서는 기다리지 않는다."""
        try:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            self.events.put(("stopped",(process,False)))
        except Exception as error:
            self.events.put(("error",f"강제 종료 실패: {type(error).__name__}"))

    def restart(self):
        """현재 봇이 종료된 뒤 변경된 코드로 다시 시작한다."""
        self.stop(restart=True)

    def update_buttons(self):
        """실행 상태에 맞춰 버튼을 켜고 전환 중 중복 조작을 막는다."""
        running = self.process is not None and self.process.poll() is None
        self.start_button.configure(state="disabled" if self.busy or running or self.closing else "normal")
        self.stop_button.configure(state="normal" if running and not self.busy and not self.closing else "disabled")
        self.restart_button.configure(state="disabled" if self.busy or self.closing else "normal")
        self.force_button.configure(state="normal" if (running or self.busy) and not self.closed else "disabled")

    def watch_sources(self):
        """기존 파일 감지 함수를 재사용해 안정화된 변경마다 한 번만 확인을 요청한다."""
        baseline = source_snapshot(project=self.name)
        pending = None
        stable_at = 0
        while not self.shutdown.wait(0.5):
            current = source_snapshot(pending or baseline, project=self.name)
            if current == baseline:
                pending = None
                continue
            if current != pending:
                pending = current
                stable_at = time.monotonic() + 1.2
                continue
            if time.monotonic() < stable_at:
                continue
            self.watch_ack.clear()
            self.events.put(("changed", changed_paths(baseline, current)))
            while not self.watch_ack.wait(0.2):
                if self.shutdown.is_set():
                    return
            baseline = source_snapshot(current, project=self.name)
            pending = None

    def confirm_change(self, paths):
        """기존 창 아래 한국어 확인·취소 팝업을 열고 메인 이벤트 처리는 계속한다."""
        if self.closing or not self.watch_enabled.get():
            self.watch_ack.set()
            return
        if self.window.grab_current() is not None:
            self.pending_change = paths
            return
        dialog = tk.Toplevel(self.window)
        self.dialog = dialog
        dialog.title(f"{self.name} 코드 변경")
        dialog.transient(self.window)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=22)
        frame.pack(fill="both", expand=True)
        names = "\n".join(f"• {path[:90]}" for path in paths[:10])
        if len(paths) > 10:
            names += f"\n외 {len(paths) - 10}개 파일"
        ttk.Label(frame, text=f"코드 변경이 감지되었습니다.\n\n{names}\n\n확인하면 변경된 코드로 봇을 재시작합니다.", wraplength=500).pack(anchor="w")
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(18, 0))
        ttk.Button(buttons, text="확인", command=self.approve_change).pack(side="right", padx=(8, 0))
        cancel = ttk.Button(buttons, text="취소", command=self.cancel_change)
        cancel.pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", self.cancel_change)
        dialog.bind("<Escape>", self.cancel_change)
        cancel.focus_set()

    def dismiss_change(self):
        """변경 확인 창을 닫고 다음 변경을 감시하도록 대기를 해제한다."""
        if self.dialog:
            if self.window.grab_current() == self.dialog:
                self.dialog.grab_release()
            self.dialog.destroy()
            self.dialog = None
        self.watch_ack.set()

    def approve_change(self):
        """코드 변경을 승인한 경우에만 봇을 재시작한다."""
        self.dismiss_change()
        self.append_log("[런처] 코드 변경을 승인했습니다.", "launcher")
        self.restart()

    def cancel_change(self, event=None):
        """취소와 팝업 닫기를 현재 실행 유지로 처리한다."""
        self.dismiss_change()
        self.append_log("[런처] 재시작을 취소했습니다. 현재 실행을 유지합니다.", "launcher")

    def drain_events(self):
        """작업 결과를 Tk 주 스레드에서 반영하고 실행 시간과 종료 상태를 갱신한다."""
        if self.closed:
            return
        try:
            self.process_events()
        except Exception as error:
            self.status.set(f"런처 처리 오류: {type(error).__name__}")
        finally:
            if not self.closed:
                if self.closing and self.close_deadline is not None and time.monotonic()>=self.close_deadline:
                    self.force_stop()
            if not self.closed:
                self.window.after(100,self.drain_events)

    def process_events(self):
        """제어 이벤트를 우선 처리하고 화면 로그는 짧은 시간 예산으로 묶어 표시한다."""
        for _ in range(30):
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.append_log(value)
            elif kind == "changed":
                self.pending_change = value
            elif kind == "started":
                self.process = value
                self.started_at = time.monotonic()
                self.reported_exit = False
                self.busy = False
                self.status.set("실행 중")
                self.append_log(f"[런처] 봇 시작 · PID {value.pid}", "launcher")
                if self.closing:
                    self.stop()
            elif kind == "stopped":
                process,restart = value
                if self.process is not process:
                    continue
                self.process = None
                self.started_at = None
                self.busy = False
                self.force_started = False
                self.status.set("정지됨")
                if self.closing:
                    self.finish_close()
                    return
                if restart and not self.force_requested.is_set():
                    self.start()
            elif kind == "error":
                self.busy = False
                self.force_started = False
                self.closing = False
                self.status.set("오류")
                self.append_log(f"[런처] {value}", "error")
        lines = []
        limit = time.monotonic()+0.008
        while len(lines)<MAX_LOG_BATCH and time.monotonic()<limit:
            try:
                lines.append(self.log_events.get_nowait())
            except queue.Empty:
                break
        if lines and not self.closing:
            self.append_log("\n".join(lines))
        if self.process and self.process.poll() is not None and not self.busy and not self.reported_exit:
            self.reported_exit = True
            self.status.set("정지됨" if self.process.returncode == 0 else "비정상 종료")
            self.append_log(f"[런처] 봇 종료 코드: {self.process.returncode}", "launcher")
        if self.process and self.process.poll() is None and self.started_at:
            elapsed = int(time.monotonic() - self.started_at)
            self.details.set(f"PID {self.process.pid}  ·  실행 시간 {elapsed // 3600:02d}:{elapsed // 60 % 60:02d}:{elapsed % 60:02d}")
        else:
            self.details.set("봇이 정지되어 있습니다. 시작 버튼으로 실행할 수 있습니다.")
        self.update_buttons()
        if self.pending_change is not None and not self.busy and self.dialog is None:
            paths, self.pending_change = self.pending_change, None
            self.confirm_change(paths)

    def close(self):
        """창 닫기 시 정상 종료를 요청하고 봇 종료 전에는 창을 유지한다."""
        if self.closing:
            self.force_stop()
            return
        self.closing = True
        self.close_deadline = time.monotonic()+20
        self.dismiss_change()
        self.update_buttons()
        if not self.busy:
            self.stop()

    def finish_close(self):
        """자식 종료 확인 후 파일 감시와 Tk 창을 종료한다."""
        self.shutdown.set()
        self.watch_ack.set()
        self.closed = True
        if self.parent is None:
            self.window.destroy()


class UnifiedLauncher:
    """같은 창의 세 독립 실행 패널과 전체 제어를 관리한다."""

    def __init__(self, window, autostart=True, watch_sources=True):
        """봇별 로그 탭을 만들고 기본 실행 시 세 프로세스를 각각 시작한다."""
        self.window,self.closing,self.finished = window,False,False
        window.title("Nexus · ORBIT · DECOY 통합 런처")
        window.geometry("1080x800")
        window.minsize(800,650)
        toolbar = ttk.Frame(window,padding=14)
        toolbar.pack(fill="x")
        self.actions = []
        for action,label in (("start","전체 시작"),("stop","전체 정지"),("restart","전체 재시작")):
            button = ttk.Button(toolbar,text=label,command=self.action_callback(action))
            button.pack(side="left",padx=(0,8))
            self.actions.append(button)
        self.summary = tk.StringVar(value="봇들을 준비하고 있습니다.")
        ttk.Label(toolbar,textvariable=self.summary).pack(side="right")
        self.tabs = ttk.Notebook(window)
        self.tabs.pack(fill="both",expand=True,padx=12,pady=(0,12))
        self.panels = {}
        for name,entrypoint in (("Nexus",ENTRYPOINT),("ORBIT",ROOT/"orbit_main.py"),("DECOY",ROOT/"decoy_main.py")):
            frame = ttk.Frame(self.tabs)
            self.tabs.add(frame,text=name)
            self.panels[name] = NexusLauncher(window,name=name,entrypoint=entrypoint,parent=frame,
                                               autostart=autostart,watch_sources=watch_sources)
        window.protocol("WM_DELETE_WINDOW",self.close)
        window.after(250,self.refresh)

    def action_callback(self, action):
        """전체 제어 버튼에 연결할 인자 없는 콜백을 만든다."""
        def invoke():
            """선택된 전체 동작을 각 패널에 독립적으로 전달한다."""
            self.perform_all(action)
        return invoke

    def perform_all(self, action):
        """한 봇의 전환 상태나 오류가 다른 봇의 제어를 막지 않게 실행한다."""
        if self.closing or self.finished:
            return
        if action not in {"start","stop","restart"}:
            raise ValueError("지원하지 않는 런처 동작입니다.")
        for panel in self.panels.values():
            if not panel.closed:
                getattr(panel,action)()

    def refresh(self):
        """봇별 상태를 탭에 표시하고 모든 봇 종료를 확인한 뒤에만 창을 닫는다."""
        if self.finished:
            return
        for index,panel in enumerate(self.panels.values()):
            self.tabs.tab(index,text=f"{panel.name} · {panel.status.get()}")
        running = sum(bool(panel.process and panel.process.poll() is None) for panel in self.panels.values())
        self.summary.set("모든 봇의 종료를 기다리는 중" if self.closing else f"실행 중 {running}/{len(self.panels)}")
        if self.closing:
            if all(panel.closed for panel in self.panels.values()):
                self.finished = True
                self.window.destroy()
                return
            if any(not panel.closed and not panel.closing and not panel.busy for panel in self.panels.values()):
                self.closing = False
                self.summary.set("종료하지 못한 봇이 있습니다. 창을 다시 닫아 재시도하세요.")
        transitioning = any(panel.busy for panel in self.panels.values())
        for button in self.actions:
            button.configure(state="disabled" if self.closing or transitioning else "normal")
        self.window.after(250,self.refresh)

    def close(self):
        """각 자식에게 정상 종료를 요청하고 종료 완료 전까지 메인 창을 유지한다."""
        if self.finished:
            return
        if self.closing:
            for panel in self.panels.values():
                if not panel.closed:
                    panel.force_stop()
            return
        self.closing = True
        for panel in self.panels.values():
            if not panel.closed:
                panel.close()


def main():
    """한 창에서 Nexus·ORBIT·DECOY를 동시에 시작하고 독립적으로 제어한다."""
    window = tk.Tk()
    UnifiedLauncher(window)
    window.mainloop()
