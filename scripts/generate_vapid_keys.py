"""Generate a VAPID key pair for Al-MIIC Web Push.

Run from the backend project root after installing requirements:
    python scripts/generate_vapid_keys.py

The private key is written locally and is deliberately not included in source ZIPs.
"""
import base64
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


backend_root = Path(__file__).resolve().parents[1]
private_path = backend_root / 'vapid_private.pem'
private_key = ec.generate_private_key(ec.SECP256R1())
private_pem = private_key.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
)
public_bytes = private_key.public_key().public_bytes(
    encoding=serialization.Encoding.X962,
    format=serialization.PublicFormat.UncompressedPoint,
)
public_key = base64.urlsafe_b64encode(public_bytes).rstrip(b'=').decode('ascii')
private_path.write_bytes(private_pem)
try:
    private_path.chmod(0o600)
except OSError:
    pass
print('WEB_PUSH_VAPID_PUBLIC_KEY=' + public_key)
print('WEB_PUSH_VAPID_PRIVATE_KEY=' + str(private_path))
print('WEB_PUSH_VAPID_SUBJECT=mailto:admin@almawrid.com.ng')
print('\nKeep vapid_private.pem private. Do not commit it or include it in source archives.')
