import pytest

from trot.session import Config, Session


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Keep every test away from the real ~/.trot and from real keys."""
    monkeypatch.setenv("TROT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TROT_SESSION", raising=False)
    return tmp_path / "home"


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


@pytest.fixture
def session(project):
    session = Session.create(Config(model="fake", cwd=str(project)))
    yield session
    session.close()
