from __future__ import annotations

import base64
import json
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


SECURITY_ALGORITHM = "x25519-ed25519-aesgcm-v1"
DEFAULT_SECURITY_CONFIG: dict[str, Any] = {
    "enabled": False,
    "algorithm": SECURITY_ALGORITHM,
    "brain": {
        "private_key_path": "config/brain_private.pem",
        "public_key_path": "config/brain_public.pem",
    },
    "node": {
        "brain_public_key_path": "config/brain_public.pem",
    },
    "session_ttl_seconds": 300,
    "handshake_ttl_seconds": 60,
    "task_ttl_seconds": 60,
}


def b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def canonical_json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def load_security_config(path: str | Path | None) -> dict[str, Any]:
    if path is None:
        return DEFAULT_SECURITY_CONFIG
    config_path = Path(path)
    if not config_path.exists():
        return DEFAULT_SECURITY_CONFIG
    loaded = json.loads(config_path.read_text())
    config = dict(DEFAULT_SECURITY_CONFIG)
    config.update({key: value for key, value in loaded.items() if key not in {"brain", "node"}})
    config["brain"] = DEFAULT_SECURITY_CONFIG["brain"] | (loaded.get("brain") or {})
    config["node"] = DEFAULT_SECURITY_CONFIG["node"] | (loaded.get("node") or {})
    if config.get("algorithm") != SECURITY_ALGORITHM:
        raise ValueError(f"unsupported security algorithm: {config.get('algorithm')}")
    return config


def should_encrypt(config_or_path: dict[str, Any] | str | Path | None) -> bool:
    if isinstance(config_or_path, dict):
        return bool(config_or_path.get("enabled"))
    return bool(load_security_config(config_or_path).get("enabled"))


def generate_brain_keypair(
    private_key_path: str | Path = "config/brain_private.pem",
    public_key_path: str | Path = "config/brain_public.pem",
    *,
    force: bool = False,
) -> tuple[Path, Path]:
    private_path = Path(private_key_path)
    public_path = Path(public_key_path)
    for candidate in (private_path, public_path):
        if candidate.exists() and not force:
            raise FileExistsError(f"security key file already exists: {candidate}")

    private_key = ed25519.Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    private_path.parent.mkdir(parents=True, exist_ok=True)
    public_path.parent.mkdir(parents=True, exist_ok=True)
    private_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    public_path.write_bytes(
        public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    return private_path, public_path


def write_default_security_config(
    path: str | Path = "config/security.json",
    *,
    private_key_path: str | Path = "config/brain_private.pem",
    public_key_path: str | Path = "config/brain_public.pem",
    force: bool = False,
) -> Path:
    private_path = Path(private_key_path)
    public_path = Path(public_key_path)
    config_path = Path(path)
    if config_path.exists() and not force:
        raise FileExistsError(f"security file already exists: {config_path}")
    private_path, public_path = generate_brain_keypair(private_path, public_path, force=force)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config = DEFAULT_SECURITY_CONFIG | {
        "brain": {"private_key_path": str(private_path), "public_key_path": str(public_path)},
        "node": {"brain_public_key_path": str(public_path)},
    }
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    return config_path


def load_private_key(path: str | Path) -> ed25519.Ed25519PrivateKey:
    key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise ValueError("security private key must be Ed25519")
    return key


def load_public_key(path: str | Path) -> ed25519.Ed25519PublicKey:
    key = serialization.load_pem_public_key(Path(path).read_bytes())
    if not isinstance(key, ed25519.Ed25519PublicKey):
        raise ValueError("security public key must be Ed25519")
    return key


def task_signing_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "conversation_id": payload.get("conversation_id"),
        "operation": payload.get("operation"),
        "params": payload.get("params") or {},
    }


def derive_session_key(shared_key: bytes, salt: bytes, client_public: str, server_public: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=f"orchestr-ops:{SECURITY_ALGORITHM}:{client_public}:{server_public}".encode(),
    ).derive(shared_key)


@dataclass
class Session:
    key: bytes
    expires_at: float


class SecureCodec:
    def __init__(self, config: dict[str, Any]) -> None:
        self.enabled = bool(config.get("enabled"))
        self.session_ttl_seconds = float(config.get("session_ttl_seconds") or 300)
        self.handshake_ttl_seconds = float(config.get("handshake_ttl_seconds") or 60)
        self.task_ttl_seconds = float(config.get("task_ttl_seconds") or 60)

    def encrypt(self, session: Session, payload: dict[str, Any], session_id: str) -> dict[str, str]:
        if session.expires_at < time.time():
            raise ValueError("secure session expired")
        nonce = secrets.token_bytes(12)
        ciphertext = AESGCM(session.key).encrypt(nonce, canonical_json(payload), session_id.encode())
        return {"session_id": session_id, "nonce": b64encode(nonce), "ciphertext": b64encode(ciphertext)}

    def decrypt(self, session: Session, envelope: dict[str, Any], session_id: str) -> dict[str, Any]:
        if session.expires_at < time.time():
            raise ValueError("secure session expired")
        nonce = b64decode(str(envelope.get("nonce") or ""))
        ciphertext = b64decode(str(envelope.get("ciphertext") or ""))
        plaintext = AESGCM(session.key).decrypt(nonce, ciphertext, session_id.encode())
        decoded = json.loads(plaintext.decode())
        if not isinstance(decoded, dict):
            raise ValueError("secure payload must be an object")
        return decoded


class BrainSecurity(SecureCodec):
    def __init__(self, config_path: str | Path | None = None) -> None:
        config = load_security_config(config_path)
        super().__init__(config)
        self.private_key = load_private_key(config["brain"]["private_key_path"]) if self.enabled else None
        self.sessions: dict[str, tuple[str, x25519.X25519PrivateKey, bytes]] = {}
        self.active_sessions: dict[str, Session] = {}
        self.session_ids: dict[str, str] = {}

    def create_handshake(self, base_url: str) -> dict[str, Any]:
        if self.private_key is None:
            raise ValueError("brain security private key is not configured")
        private_key = x25519.X25519PrivateKey.generate()
        public_key = b64encode(
            private_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        )
        nonce = secrets.token_bytes(16)
        request = {"client_public_key": public_key, "issued_at": time.time(), "nonce": b64encode(nonce)}
        request["signature"] = b64encode(self.private_key.sign(canonical_json(request)))
        self.sessions[base_url] = (public_key, private_key, nonce)
        return request

    def accept_handshake(self, base_url: str, response: dict[str, Any]) -> str:
        client_public, private_key, nonce = self.sessions.pop(base_url)
        session_id = str(response["session_id"])
        server_public = str(response["server_public_key"])
        peer_public = x25519.X25519PublicKey.from_public_bytes(b64decode(server_public))
        shared_key = private_key.exchange(peer_public)
        key = derive_session_key(shared_key, nonce, client_public, server_public)
        self.active_sessions[base_url] = Session(key=key, expires_at=float(response["expires_at"]))
        self.session_ids[base_url] = session_id
        return session_id

    def sign_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.private_key is None:
            raise ValueError("brain security private key is not configured")
        signed = dict(payload)
        auth = {"issued_at": time.time(), "expires_at": time.time() + self.task_ttl_seconds}
        message = task_signing_payload(signed) | {"issued_at": auth["issued_at"], "expires_at": auth["expires_at"]}
        auth["signature"] = b64encode(self.private_key.sign(canonical_json(message)))
        signed["auth"] = auth
        return signed


class NodeSecurity(SecureCodec):
    def __init__(self, config_path: str | Path | None = None) -> None:
        config = load_security_config(config_path)
        super().__init__(config)
        self.brain_public_key = load_public_key(config["node"]["brain_public_key_path"]) if self.enabled else None
        self.sessions: dict[str, Session] = {}

    def accept_handshake(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.brain_public_key is None:
            raise ValueError("node security public key is not configured")
        issued_at = float(request.get("issued_at") or 0)
        if abs(time.time() - issued_at) > self.handshake_ttl_seconds:
            raise ValueError("secure handshake expired")
        signed = {
            "client_public_key": request.get("client_public_key"),
            "issued_at": request.get("issued_at"),
            "nonce": request.get("nonce"),
        }
        try:
            self.brain_public_key.verify(b64decode(str(request.get("signature") or "")), canonical_json(signed))
        except InvalidSignature as exc:
            raise ValueError("invalid brain handshake signature") from exc

        server_private = x25519.X25519PrivateKey.generate()
        server_public = b64encode(
            server_private.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        )
        client_public = str(request["client_public_key"])
        peer_public = x25519.X25519PublicKey.from_public_bytes(b64decode(client_public))
        key = derive_session_key(
            server_private.exchange(peer_public),
            b64decode(str(request["nonce"])),
            client_public,
            server_public,
        )
        session_id = b64encode(secrets.token_bytes(18))
        expires_at = time.time() + self.session_ttl_seconds
        self.sessions[session_id] = Session(key=key, expires_at=expires_at)
        return {"session_id": session_id, "server_public_key": server_public, "expires_at": expires_at}

    def accept_peer_handshake(self, request: dict[str, Any]) -> dict[str, Any]:
        server_private = x25519.X25519PrivateKey.generate()
        server_public = b64encode(
            server_private.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        )
        client_public = str(request["client_public_key"])
        peer_public = x25519.X25519PublicKey.from_public_bytes(b64decode(client_public))
        key = derive_session_key(
            server_private.exchange(peer_public),
            b64decode(str(request["nonce"])),
            client_public,
            server_public,
        )
        session_id = b64encode(secrets.token_bytes(18))
        expires_at = time.time() + self.session_ttl_seconds
        self.sessions[session_id] = Session(key=key, expires_at=expires_at)
        return {
            "type": "secure_peer_handshake_response",
            "session_id": session_id,
            "server_public_key": server_public,
            "expires_at": expires_at,
        }

    def decrypt_envelope(self, envelope: dict[str, Any]) -> dict[str, Any]:
        session_id = str(envelope.get("session_id") or "")
        session = self.sessions.get(session_id)
        if session is None:
            raise ValueError("unknown secure session")
        return self.decrypt(session, envelope, session_id)

    def encrypt_for_session(self, session_id: str, payload: dict[str, Any]) -> dict[str, str]:
        session = self.sessions.get(session_id)
        if session is None:
            raise ValueError("unknown secure session")
        return self.encrypt(session, payload, session_id)

    def verify_task(self, payload: dict[str, Any]) -> None:
        if self.brain_public_key is None:
            raise ValueError("node security public key is not configured")
        auth = payload.get("auth")
        if not isinstance(auth, dict):
            raise ValueError("missing task auth")
        expires_at = float(auth.get("expires_at") or 0)
        if expires_at < time.time():
            raise ValueError("task auth expired")
        message = task_signing_payload(payload) | {
            "issued_at": auth.get("issued_at"),
            "expires_at": auth.get("expires_at"),
        }
        try:
            self.brain_public_key.verify(b64decode(str(auth.get("signature") or "")), canonical_json(message))
        except InvalidSignature as exc:
            raise ValueError("invalid task signature") from exc


@dataclass
class PrivateAgentSecurity(SecureCodec):
    config_path: str | Path | None = None
    node_security: NodeSecurity = field(init=False)
    session_id: str | None = None
    _client_public: str | None = None
    _private_key: x25519.X25519PrivateKey | None = None
    _nonce: bytes | None = None
    _session: Session | None = None

    def __post_init__(self) -> None:
        self.node_security = NodeSecurity(self.config_path)
        super().__init__(load_security_config(self.config_path))

    def create_peer_handshake(self) -> dict[str, Any]:
        private_key = x25519.X25519PrivateKey.generate()
        public_key = b64encode(
            private_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        )
        nonce = secrets.token_bytes(16)
        self._client_public = public_key
        self._private_key = private_key
        self._nonce = nonce
        return {"type": "secure_peer_handshake", "client_public_key": public_key, "nonce": b64encode(nonce)}

    def accept_peer_handshake(self, response: dict[str, Any]) -> None:
        if self._client_public is None or self._private_key is None or self._nonce is None:
            raise ValueError("secure peer handshake was not started")
        self.session_id = str(response["session_id"])
        server_public = str(response["server_public_key"])
        peer_public = x25519.X25519PublicKey.from_public_bytes(b64decode(server_public))
        key = derive_session_key(
            self._private_key.exchange(peer_public),
            self._nonce,
            self._client_public,
            server_public,
        )
        self._session = Session(key=key, expires_at=float(response["expires_at"]))

    def encrypt_message(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.session_id is None or self._session is None:
            raise ValueError("secure peer session is not ready")
        return {"secure": self.encrypt(self._session, payload, self.session_id)}

    def decrypt_message(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.session_id is None or self._session is None:
            raise ValueError("secure peer session is not ready")
        return self.decrypt(self._session, payload["secure"], self.session_id)

    def verify_task(self, payload: dict[str, Any]) -> None:
        self.node_security.verify_task(payload)


class PeerClientSecurity(SecureCodec):
    def __init__(self, config_path: str | Path | None = None) -> None:
        config = load_security_config(config_path)
        super().__init__(config)
        self._client_public: str | None = None
        self._private_key: x25519.X25519PrivateKey | None = None
        self._nonce: bytes | None = None
        self.session_id: str | None = None
        self.session: Session | None = None

    def create_handshake(self) -> dict[str, Any]:
        private_key = x25519.X25519PrivateKey.generate()
        public_key = b64encode(
            private_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        )
        nonce = secrets.token_bytes(16)
        self._client_public = public_key
        self._private_key = private_key
        self._nonce = nonce
        return {"client_public_key": public_key, "nonce": b64encode(nonce)}

    def accept_handshake(self, response: dict[str, Any]) -> None:
        if self._client_public is None or self._private_key is None or self._nonce is None:
            raise ValueError("secure peer handshake was not started")
        self.session_id = str(response["session_id"])
        server_public = str(response["server_public_key"])
        peer_public = x25519.X25519PublicKey.from_public_bytes(b64decode(server_public))
        key = derive_session_key(
            self._private_key.exchange(peer_public),
            self._nonce,
            self._client_public,
            server_public,
        )
        self.session = Session(key=key, expires_at=float(response["expires_at"]))

    def encrypt_request(self, payload: dict[str, Any]) -> dict[str, str]:
        if self.session_id is None or self.session is None:
            raise ValueError("secure peer session is not ready")
        return self.encrypt(self.session, payload, self.session_id)

    def decrypt_response(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.session_id is None or self.session is None:
            raise ValueError("secure peer session is not ready")
        return self.decrypt(self.session, payload, self.session_id)
