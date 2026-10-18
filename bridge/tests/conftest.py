"""Portable tests never connect to a network, including localhost/DNS."""
import socket
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import pytest

@pytest.fixture(autouse=True)
def deny_test_network(monkeypatch):
    def denied(*args,**kwargs):raise AssertionError('network disabled in portable bridge tests')
    monkeypatch.setattr(socket.socket,'connect',denied)
    monkeypatch.setattr(socket.socket,'connect_ex',denied)
    monkeypatch.setattr(socket.socket,'sendto',denied)
    monkeypatch.setattr(socket,'getaddrinfo',denied)
