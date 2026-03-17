#!/usr/bin/env python3
import os
import sys
import time
import json
import signal
import logging
import subprocess
from dataclasses import dataclass, asdict
from typing import Optional

import psutil


@dataclass
class Config:
    bot_command: list
    cpu_threshold_percent: float = 85.0
    memory_threshold_mb: float = 1500.0
    high_cpu_duration_sec: int = 20
    check_interval_sec: int = 2
    restart_cooldown_sec: int = 30
    graceful_shutdown_timeout_sec: int = 10
    max_restarts_per_hour: int = 8
    state_file: str = "watchdog_state.json"
    log_file: str = "watchdog.log"


class RestartLimiter:
    def __init__(self, max_restarts_per_hour: int):
        self.max_restarts_per_hour = max_restarts_per_hour
        self.restart_timestamps = []

    def allow_restart(self) -> bool:
        now = time.time()
        one_hour_ago = now - 3600
        self.restart_timestamps = [ts for ts in self.restart_timestamps if ts >= one_hour_ago]
        return len(self.restart_timestamps) < self.max_restarts_per_hour

    def record_restart(self):
        self.restart_timestamps.append(time.time())


class VoiceBotWatchdog:
    def __init__(self, config: Config):
        self.config = config
        self.process: Optional[subprocess.Popen] = None
        self.high_cpu_start_time: Optional[float] = None
        self.last_restart_time: float = 0
        self.restart_limiter = RestartLimiter(config.max_restarts_per_hour)
        self.running = True

        self._setup_logging()
        self._register_signals()

    def _setup_logging(self):
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s | %(levelname)s | %(message)s",
            handlers=[
                logging.FileHandler(self.config.log_file),
                logging.StreamHandler(sys.stdout),
            ],
        )

    def _register_signals(self):
        signal.signal(signal.SIGINT, self._handle_exit)
        signal.signal(signal.SIGTERM, self._handle_exit)

    def _handle_exit(self, signum, frame):
        logging.info("Received shutdown signal. Stopping watchdog.")
        self.running = False
        self.stop_bot()

    def save_state(self):
        state = {
            "pid": self.process.pid if self.process else None,
            "high_cpu_start_time": self.high_cpu_start_time,
            "last_restart_time": self.last_restart_time,
        }
        try:
            with open(self.config.state_file, "w") as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            logging.warning(f"Failed to save state: {e}")

    def start_bot(self):
        if self.process and self.process.poll() is None:
            logging.info("Bot is already running.")
            return

        logging.info(f"Starting voice bot: {' '.join(self.config.bot_command)}")
        self.process = subprocess.Popen(
            self.config.bot_command,
            stdout=sys.stdout,
            stderr=sys.stderr,
            preexec_fn=os.setsid if os.name != "nt" else None,
        )

        try:
            psutil.Process(self.process.pid).cpu_percent(interval=None)
        except Exception:
            pass

        self.high_cpu_start_time = None
        self.save_state()

    def stop_bot(self):
        if not self.process:
            return

        if self.process.poll() is not None:
            logging.info("Bot process already stopped.")
            return

        logging.warning(f"Stopping bot process PID={self.process.pid}")

        try:
            if os.name != "nt":
                os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
            else:
                self.process.terminate()

            self.process.wait(timeout=self.config.graceful_shutdown_timeout_sec)
            logging.info("Bot stopped gracefully.")
        except subprocess.TimeoutExpired:
            logging.warning("Graceful shutdown timed out. Killing bot.")
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
                else:
                    self.process.kill()
            except Exception as e:
                logging.error(f"Failed to kill process: {e}")
        except Exception as e:
            logging.error(f"Error while stopping bot: {e}")

        self.save_state()

    def restart_bot(self, reason: str):
        now = time.time()

        if now - self.last_restart_time < self.config.restart_cooldown_sec:
            logging.warning("Restart skipped due to cooldown.")
            return

        if not self.restart_limiter.allow_restart():
            logging.error("Restart limit reached. Not restarting to avoid loop.")
            return

        logging.warning(f"Restarting bot. Reason: {reason}")
        self.stop_bot()
        time.sleep(2)
        self.start_bot()

        self.last_restart_time = time.time()
        self.restart_limiter.record_restart()
        self.save_state()

    def is_bot_alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def get_metrics(self):
        if not self.is_bot_alive():
            return None

        try:
            proc = psutil.Process(self.process.pid)
            cpu = proc.cpu_percent(interval=0.5)
            mem_mb = proc.memory_info().rss / (1024 * 1024)
            threads = proc.num_threads()
            return {
                "cpu_percent": cpu,
                "memory_mb": mem_mb,
                "threads": threads,
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            logging.warning(f"Could not fetch process metrics: {e}")
            return None

    def monitor(self):
        self.start_bot()

        while self.running:
            if not self.is_bot_alive():
                logging.error("Bot process died unexpectedly. Restarting.")
                self.start_bot()
                time.sleep(self.config.check_interval_sec)
                continue

            metrics = self.get_metrics()
            if metrics is None:
                time.sleep(self.config.check_interval_sec)
                continue

            cpu = metrics["cpu_percent"]
            mem = metrics["memory_mb"]
            threads = metrics["threads"]

            logging.info(
                f"PID={self.process.pid} | CPU={cpu:.1f}% | MEM={mem:.1f}MB | THREADS={threads}"
            )

            if mem > self.config.memory_threshold_mb:
                self.restart_bot(f"Memory exceeded threshold: {mem:.1f}MB")
                time.sleep(self.config.check_interval_sec)
                continue

            if cpu >= self.config.cpu_threshold_percent:
                if self.high_cpu_start_time is None:
                    self.high_cpu_start_time = time.time()
                    logging.warning(
                        f"High CPU detected ({cpu:.1f}%). Starting timer."
                    )
                else:
                    elapsed = time.time() - self.high_cpu_start_time
                    if elapsed >= self.config.high_cpu_duration_sec:
                        self.restart_bot(
                            f"CPU stayed above {self.config.cpu_threshold_percent}% "
                            f"for {elapsed:.1f}s"
                        )
                        self.high_cpu_start_time = None
            else:
                if self.high_cpu_start_time is not None:
                    logging.info("CPU back to normal. Resetting high CPU timer.")
                self.high_cpu_start_time = None

            self.save_state()
            time.sleep(self.config.check_interval_sec)


def load_config() -> Config:
    """
    Change bot_command to your actual voice bot start command.
    Examples:
      ["python", "app.py"]
      ["node", "server.js"]
      ["./voice_bot_binary"]
    """
    return Config(
        bot_command=["python", "voice_bot.py"],
        cpu_threshold_percent=85.0,
        memory_threshold_mb=1500.0,
        high_cpu_duration_sec=20,
        check_interval_sec=2,
        restart_cooldown_sec=30,
        graceful_shutdown_timeout_sec=10,
        max_restarts_per_hour=8,
        state_file="watchdog_state.json",
        log_file="watchdog.log",
    )


if __name__ == "__main__":
    cfg = load_config()
    watchdog = VoiceBotWatchdog(cfg)
    watchdog.monitor()
