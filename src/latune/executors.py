from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Protocol


class Executor(Protocol):
    def run(self, command: str) -> str:
        ...


class CommandError(RuntimeError):
    pass


@dataclass
class LocalExecutor:
    timeout: int | None = None
    check: bool = True

    def run(self, command: str) -> str:
        result = subprocess.run(
            command,
            shell=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=self.timeout,
            check=False,
        )
        if self.check and result.returncode != 0:
            raise CommandError(f"Command failed ({result.returncode}): {command}\n{result.stdout}")
        return result.stdout


@dataclass
class SSHExecutor:
    host: str
    username: str | None = None
    port: int = 22
    password_env: str = "LATUNE_SSH_PASSWORD"
    timeout: int | None = None

    def run(self, command: str) -> str:
        try:
            import paramiko
        except ImportError as exc:
            raise RuntimeError("Install paramiko to use SSHExecutor") from exc

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=self.host,
            port=self.port,
            username=self.username,
            password=os.getenv(self.password_env),
            timeout=self.timeout,
        )
        try:
            _stdin, stdout, stderr = client.exec_command(command, timeout=self.timeout)
            exit_status = stdout.channel.recv_exit_status()
            output = stdout.read().decode()
            error = stderr.read().decode()
            if exit_status != 0:
                raise CommandError(f"SSH command failed ({exit_status}): {command}\n{error}")
            return output
        finally:
            client.close()


@dataclass
class DryRunExecutor:
    prefix: str = "[dry-run]"

    def run(self, command: str) -> str:
        print(f"{self.prefix} {command}")
        return ""

