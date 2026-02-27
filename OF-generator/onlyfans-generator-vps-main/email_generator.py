import os
import re
import time
from typing import Dict, Optional, Set

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BASE_URL = "https://api.temp-mail.io/v1"
REQUEST_TIMEOUT = 20

# Polling z backoff ogranicza liczbę zapytań przy długim oczekiwaniu.
POLL_INTERVAL_START = 6
POLL_INTERVAL_MAX = 20

_CLIENTS_BY_EMAIL: Dict[str, "TempMailClient"] = {}


class TempMailClient:
    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.getenv("TEMP_MAIL_API_KEY")
        if not self.api_key:
            raise ValueError(
                "Brak TEMP_MAIL_API_KEY. Ustaw zmienną środowiskową lub plik .env."
            )
        self.session = requests.Session()
        self.session.headers["X-API-Key"] = self.api_key
        # Temp-mail API bywa odrzucane przez proxy DC/rotacyjne (400/403).
        # Używamy połączenia bezpośredniego, żeby zmniejszyć liczbę faili.
        self.session.trust_env = False
        self.email: Optional[str] = None
        self.ttl: Optional[int] = None
        self.seen_message_ids: Set[str] = set()

    def list_domains(self) -> list:
        response = self.session.get(f"{BASE_URL}/domains", timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        return data.get("domains", [])

    def create_email(self, domain: Optional[str] = None) -> dict:
        payload = {"domain": domain} if domain else None
        response = self.session.post(
            f"{BASE_URL}/emails",
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code >= 400:
            # Zwracamy więcej kontekstu niż samo "400 Client Error".
            raise ValueError(f"Temp-mail create_email failed: HTTP {response.status_code}, body={response.text[:300]}")
        data = response.json()
        self.email = data.get("email")
        self.ttl = data.get("ttl", 86400)
        if not self.email:
            raise ValueError("API nie zwróciło adresu email.")
        return data

    def get_messages(self, email: Optional[str] = None) -> list:
        addr = email or self.email
        if not addr:
            raise ValueError("Brak adresu email.")
        response = self.session.get(
            f"{BASE_URL}/emails/{addr}/messages",
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        return response.json().get("messages", [])

    def get_message(self, message_id: str) -> dict:
        response = self.session.get(
            f"{BASE_URL}/messages/{message_id}",
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        return response.json()

    def get_latest_registration_link(self, email: Optional[str] = None) -> str:
        """
        1 request na listę wiadomości.
        Dodatkowe requesty do detali tylko dla nowych wiadomości, każda maksymalnie raz.
        """
        messages = self.get_messages(email)
        if not messages:
            return "NO_CODE"

        # Najnowsze najpierw.
        sorted_messages = sorted(messages, key=lambda m: m.get("created_at", ""), reverse=True)
        new_messages = [m for m in sorted_messages if m.get("id") and m.get("id") not in self.seen_message_ids]
        if not new_messages:
            return "NO_CODE"

        for msg in new_messages:
            msg_id = msg.get("id")
            if not msg_id:
                continue

            # Szybka próba bez requestu detail.
            list_text = " ".join(
                [
                    msg.get("subject", "") or "",
                    msg.get("body_text", "") or "",
                    msg.get("body_html", "") or "",
                    msg.get("from", "") or "",
                ]
            )
            link = find_link_in_text(list_text)
            if link:
                # Uznajemy wiadomość za przetworzoną dopiero gdy udało się coś z niej wyciągnąć.
                self.seen_message_ids.add(msg_id)
                return link

            # Detail pobieramy tylko gdy z listy nie udało się wyciągnąć linku.
            try:
                details = self.get_message(msg_id)
                full_text = " ".join(
                    [
                        details.get("subject", "") or "",
                        details.get("body_text", "") or "",
                        details.get("body_html", "") or "",
                    ]
                )
                link = find_link_in_text(full_text)
                # Jeśli request do detali się udał, oznacz wiadomość jako seen
                # (nawet jeśli nie znaleźliśmy linku), żeby nie mielić jej w kółko.
                self.seen_message_ids.add(msg_id)
                if link:
                    return link
            except Exception:
                # Gdy pobranie detali się wysypie (timeout/proxy), NIE oznaczamy jako seen,
                # żeby w kolejnych pollach spróbować ponownie.
                continue

        return "NO_CODE"


def get_email(mailDomain):
    """
    Kompatybilny interfejs dla reszty projektu:
    - "email": adres
    - "id": identyfikator używany później przez blocking (tu: też adres)
    """
    _ = mailDomain
    try:
        client = TempMailClient()
        # Minimalna liczba requestów: pojedynczy POST /v1/emails bez wyboru domeny.
        data = client.create_email()
        email = data.get("email")
        if not email:
            return {"email": "error", "id": "error"}
        _CLIENTS_BY_EMAIL[email] = client
        return {"email": email, "id": email}
    except Exception as e:
        print(f"Error creating email: {e}")
        return {"email": "error", "id": "error"}


def check_email_otp(emailID):
    try:
        client = _CLIENTS_BY_EMAIL.get(emailID)
        if client is None:
            client = TempMailClient()
            client.email = emailID
            _CLIENTS_BY_EMAIL[emailID] = client
        return client.get_latest_registration_link(emailID)
    except Exception as e:
        print(f"Error checking OTP: {e}")
        return "NO_CODE"


def find_link_in_text(text):
    if not text:
        return None
    # Bardziej tolerancyjne dopasowanie:
    # - pozwala na różne formaty tokenów i querystringów
    # - ucina na pierwszej spacji/cudzysłowie/'>' żeby nie łapać całego HTML-a
    pattern = r"https://onlyfans\.com/action/email/registration[^\s\"'<>]+"
    m = re.search(pattern, text)
    return m.group(0) if m else None


def blocking(emailID, max_wait_time=120):
    start_time = time.time()
    interval = POLL_INTERVAL_START
    while time.time() - start_time < max_wait_time:
        try:
            code = check_email_otp(emailID)
            if code and code != "NO_CODE":
                print(f"✅ Odebrany kod: {code}")
                return code
        except Exception as error:
            print(f"⚠️ Błąd pobierania kodu: {error}")
        time.sleep(interval)
        interval = min(POLL_INTERVAL_MAX, interval + 2)
    print("❌ Nie udało się pobrać kodu w wyznaczonym czasie.")
    raise Exception("❌ Nie udało się pobrać kodu w wyznaczonym czasie.")



