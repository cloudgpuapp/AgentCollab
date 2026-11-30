"""Signing in with Google: the round trip, who is let in, who they become, and what a session is worth."""

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from agentcollab.hub import create_app
from agentcollab.sdk import Client
from agentcollab.signin import CALLBACK, Google, allowed_list

from .conftest import ADMIN, _serve

CLIENT_ID = "1234-test.apps.googleusercontent.com"


class FakeGoogle:
    """Google's token endpoint: hands out an ID token for the account that is 'signing in'."""

    def __init__(self):
        self.account = {"sub": "g-100", "email": "mahi@gmail.com", "email_verified": True, "name": "Mahi"}
        self.claims: dict = {}          # what the next ID token says on top of (or instead of) the usual
        self.challenge = self.nonce = ""
        self.exchanges: list[dict] = []
        self.status = 200

    def token(self, **claims) -> str:
        body = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "exp": time.time() + 3600,
                "nonce": self.nonce, **self.account, **claims}
        part = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
        return f"{part({'alg': 'RS256'})}.{part(body)}.c2lnbmF0dXJl"

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://oauth2.googleapis.com/token"
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.exchanges.append(form)
        made = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        if self.status != 200 or form["client_secret"] != "s3cret" or made != self.challenge:
            return httpx.Response(400 if self.status == 200 else self.status, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"access_token": "ya29.x", "id_token": self.token(**self.claims)})


@pytest.fixture
def google():
    return FakeGoogle()


@pytest.fixture
def hub(database, tmp_path, google):
    app = create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files"), google=Google(
        CLIENT_ID, "s3cret", "mahi@gmail.com=mahi, ann@example.com, @corp.example",
        transport=httpx.MockTransport(google.handler)))
    server, t, url = _serve(app)
    app.state.url = url
    yield url
    server.should_exit = True
    t.join(5)


def start(hub: str, google: FakeGoogle) -> tuple[httpx.Client, str]:
    """Press 'Sign in with Google'; returns the browser and the state Google would send back."""
    browser = httpx.Client(base_url=hub, follow_redirects=False)
    r = browser.get("/ui/login/google")
    assert r.status_code == 303 and r.headers["location"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    asked = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    assert asked["client_id"] == CLIENT_ID and asked["response_type"] == "code"
    assert asked["scope"] == "openid email profile"
    assert asked["redirect_uri"] == hub + CALLBACK and asked["code_challenge_method"] == "S256"
    google.challenge, google.nonce = asked["code_challenge"], asked["nonce"]
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/ui/login/google" in cookie
    return browser, asked["state"]


def test_a_listed_account_signs_in_and_is_the_person_the_operator_named(hub, google):
    page = httpx.get(hub).text
    assert 'href="/ui/login/google"' in page and "Sign in with Google" in page and 'name="token"' in page
    browser, state = start(hub, google)
    r = browser.get(CALLBACK, params={"code": "4/abc", "state": state})
    assert r.status_code == 200 and "Signed in as mahi" in r.text and 'http-equiv="refresh"' in r.text
    cookie = r.headers["set-cookie"].lower()
    assert "ac_token=ac_login_" in cookie and "httponly" in cookie and "samesite=strict" in cookie
    assert google.exchanges[0]["code"] == "4/abc" and google.exchanges[0]["redirect_uri"] == hub + CALLBACK
    assert 'id="sidebar"' in browser.get("/").text                       # in: the app, not the sign-in page
    me = Client(hub, browser.cookies["ac_token"])
    assert me.me()["name"] == "mahi" and me.me()["kind"] == "human"   # the operator, not a second person
    audit = Client(hub, ADMIN).audit()
    assert any(a["action"] == "signin" and a["target"] == "mahi@gmail.com" for a in audit)
    # signing out ends that session for good; the operator's own token is untouched
    token = browser.cookies["ac_token"]
    browser.post("/ui/logout")
    assert httpx.get(f"{hub}/api/me", headers={"X-Agent-Token": token}).status_code == 401
    assert Client(hub, ADMIN).me()["name"] == "mahi"


def test_an_unnamed_address_becomes_a_new_person_and_stays_that_person(hub, google):
    google.account = {"sub": "g-200", "email": "Ann@Example.com", "email_verified": True}
    browser, state = start(hub, google)
    assert "Signed in as ann" in browser.get(CALLBACK, params={"code": "c", "state": state}).text
    # the address changes at Google; the account is the same, so the person is too
    google.account["email"] = "ann@example.com"
    again, state = start(hub, google)
    assert "Signed in as ann" in again.get(CALLBACK, params={"code": "c", "state": state}).text
    people = [a["name"] for a in Client(hub, ADMIN).agents() if a["kind"] == "human"]
    assert sorted(people) == ["ann", "mahi"]


def test_a_name_that_happens_to_match_does_not_hand_over_an_account(hub, google):
    """ann@example.com is listed without a name. A person called 'ann' already exists: the newcomer is not her."""
    Client(hub, ADMIN).register("ann", runtime="web", kind="human")
    google.account = {"sub": "g-300", "email": "ann@example.com", "email_verified": True}
    browser, state = start(hub, google)
    assert "Signed in as ann-2" in browser.get(CALLBACK, params={"code": "c", "state": state}).text


def test_a_workspace_domain_lets_its_own_accounts_in_and_no_lookalike(hub, google):
    google.account = {"sub": "g-400", "email": "bo@corp.example", "email_verified": True, "hd": "corp.example"}
    browser, state = start(hub, google)
    assert "Signed in as bo" in browser.get(CALLBACK, params={"code": "c", "state": state}).text
    # a personal Google account that only carries an address of that domain is not an account of the domain
    google.account = {"sub": "g-401", "email": "eve@corp.example", "email_verified": True}
    browser, state = start(hub, google)
    r = browser.get(CALLBACK, params={"code": "c", "state": state})
    assert r.status_code == 403 and "is not on this hub" in r.text


@pytest.mark.parametrize("change, said", [
    ({"account": {"sub": "g-9", "email": "stranger@gmail.com", "email_verified": True}}, "is not on this hub"),
    ({"claims": {"email_verified": False}}, "no verified email"),
    ({"claims": {"aud": "someone-else.apps.googleusercontent.com"}}, "not meant for this sign-in"),
    ({"claims": {"iss": "https://accounts.example.com"}}, "not meant for this sign-in"),
    ({"claims": {"nonce": "replayed"}}, "not meant for this sign-in"),
    ({"claims": {"exp": 1_000_000_000}}, "not meant for this sign-in"),
    ({"status": 500}, "did not accept"),
])
def test_everything_else_is_turned_away(hub, google, change, said):
    for key, value in change.items():
        setattr(google, key, value)
    browser, state = start(hub, google)
    r = browser.get(CALLBACK, params={"code": "c", "state": state})
    assert r.status_code == 403 and said in r.text and "ac_token" not in r.headers.get("set-cookie", "")
    assert "Sign in to AgentCollab" in browser.get("/").text            # still outside
    if "account" in change:                                             # a refusal is on record, by address
        assert any(a["action"] == "signin.refused" and a["target"] == "stranger@gmail.com"
                   for a in Client(hub, ADMIN).audit())


def test_a_sign_in_must_come_back_to_the_browser_that_started_it(hub, google):
    browser, state = start(hub, google)
    other = httpx.Client(base_url=hub, follow_redirects=False)                       # no cookie: someone else's link
    assert "not started from this browser" in other.get(CALLBACK, params={"code": "c", "state": state}).text
    assert "not started from this browser" in browser.get(CALLBACK, params={"code": "c", "state": "forged"}).text
    assert google.exchanges == []                                                    # the code was never spent
    assert "cancelled" in browser.get(CALLBACK, params={"error": "access_denied", "state": state}).text


def test_a_session_is_a_person_for_a_while_and_never_an_agent(hub_app_store):
    store = hub_app_store
    token = store.start_login("mahi", "google", "mahi@gmail.com")
    assert store.agent_by_token(token)["name"] == "mahi"
    assert store.agent_by_token(store.start_login("mahi", "google", seconds=-1)) is None      # run out
    store.rotate_token("mahi")
    assert store.agent_by_token(token) is None                         # a new token ends every browser session
    store.register_agent("bot")
    with pytest.raises(Exception, match="not a person"):
        store.start_login("bot", "google")
    with pytest.raises(Exception, match="an agent here"):
        store.person_for("bot", "bot@example.com")


@pytest.fixture
def hub_app_store(database, tmp_path):
    return create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files")).state.store


def test_without_a_client_there_is_no_google_button(database, tmp_path, monkeypatch):
    for name in ("AGENTCOLLAB_GOOGLE_CLIENT_ID", "AGENTCOLLAB_GOOGLE_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    server, t, url = _serve(create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files")))
    try:
        page = httpx.get(url).text
        assert "Sign in" in page and "Google" not in page and 'name="token"' in page
        assert httpx.get(f"{url}/ui/login/google").status_code == 404
        assert httpx.get(f"{url}{CALLBACK}", params={"code": "c", "state": "s"}).status_code == 404
    finally:
        server.should_exit = True
        t.join(5)


def test_the_list_of_who_may_come_in():
    people, domains = allowed_list(" Ann@Example.com = ann , bob@example.com; @Corp.Example ,, nonsense")
    assert people == {"ann@example.com": "ann", "bob@example.com": None} and domains == {"corp.example"}
    assert allowed_list(None) == ({}, set())
