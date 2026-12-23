import logging
import select
import socket
import struct
import threading
import time

from pyccan.api.base.PlatformDefaults import PlatformDefaults
from pyccan.api.base.CCAN_Error import CCAN_Error, CCAN_ErrorCode

# Gleiche Abhängigkeiten wie TCPStandaloneClient (tcp_adapter.py):
from pyccan.src.ccan_platform.protocols.events.factory import EventFactory
from pyccan.src.ccan_platform.services.request_address_handling import RequestAddressHelper

# TODO: Importpfad an die tatsächliche Lage von tcp_adapter.py anpassen.
from pyccan.src.ccan_platform.adapters.tcp_adapter import TCPFraming
from pyccan.src.ccan_platform.master_config import MASTER_CONFIG
from pyccan.src.ccan_platform.context import CCAN_CONTEXT
from pyccan.src.ccan_platform.context import CCANContextLevel
from pyccan.src.ccan_platform.utils.config_loader import CCANConfig



_LOGGER = logging.getLogger(__name__)


def _default_config_loader():
    """Liefert den config_loader, den RequestAddressHelper benötigt.

    TODO: So erzeugen, wie es die Sniffer-Apps beim TCPStandaloneClient tun.
    Alternativ den config_loader dem Konstruktor von TCP_Client übergeben.
    """
    pass
    #raise NotImplementedError(
    #    "Kein config_loader verfügbar: bitte an TCP_Client übergeben "
    #    "oder _default_config_loader() ausimplementieren."
    #)

class TCP_Client:
    """Drop-in-Ersatz für UDP_Client auf Basis einer TCP-Verbindung.

    Statt zwei UDP-Sockets (Management + Message) gibt es eine TCP-Verbindung.
    Adressvergabe: wie TCPStandaloneClient über RequestAddressHelper.
    """

    # Hart kodierte Verbindungsdaten (vorerst):
    SERVER_ADDRESS = "ccan-server" 
    SERVER_PORT = 5000  # TODO: Platzhalter

    CONNECT_TIMEOUT = 2.0  # TCP-Verbindungsaufbau
    HANDSHAKE_TIMEOUT = 1.0  # Warten auf die Adress-Antwort (wie TCPStandaloneClient)
    RETRY_DELAY = 0.2  # Pause zwischen den Verbindungsversuchen
    RECV_CHUNK_SIZE = 4096

    def __init__(self, my_server_address=None, config_loader=None):
        # my_server_address wird nur aus Kompatibilitätsgründen angenommen und
        # ignoriert: die Verbindungsdaten sind (vorerst) hart kodiert.
        self.__server_address = (self.SERVER_ADDRESS, self.SERVER_PORT)
        self.__ccan_address = PlatformDefaults.INVALID_CCAN_ADDRESS
        self.__requested_ccan_address = PlatformDefaults.INVALID_CCAN_ADDRESS
        self.__is_connected = False


        config_loader = CCANConfig()
        config_loader.load('setup')

        if not CCAN_CONTEXT.initialized:
            CCAN_CONTEXT.initialize(config_loader,CCANContextLevel.SERVER)
        
        self.__sock = None
        self.__rx_buffer = bytearray()
        self.__send_lock = threading.Lock()
      
        self.__handler = RequestAddressHelper(config_loader=config_loader)

    # ------------------------------------------------------------------
    # Öffentliche API (wie UDP_Client)
    # ------------------------------------------------------------------
    def set_client_ccan_address(self, my_ccan_address):
        # Der TCP-Server vergibt die Adresse selbst. Der Wunsch wird nur
        # gemerkt, um nach dem Connect eine Abweichung zu melden.
        self.__requested_ccan_address = my_ccan_address
        self.__ccan_address = my_ccan_address

    def connect(self, attempts=5):
        if self.__is_connected:
            return True

        while attempts > 0:
            if self.__connect():
                return True
            attempts -= 1
            if attempts > 0:
                time.sleep(self.RETRY_DELAY)

        raise CCAN_Error(CCAN_ErrorCode.SERVER_NOT_REACHABLE, "Could not connect.")

    def stay_connected(self):
        # Bei TCP nicht nötig: die Verbindung selbst ist der "Alive"-Beweis.
        # Keepalive auf Socket-Ebene wird in __connect() aktiviert.
        pass

    def receive(self, my_timeout):
        """Wartet maximal my_timeout Sekunden auf ein Event.

        Rückgabe: (event, server_address) -- analog zu (message, address) beim UDP-Client.
        Bei Timeout: TimeoutError (wie beim UDP-Client).
        """
        event = self.__receive_event(my_timeout)
        return event, self.__server_address

    def send(self, my_message):
        """Sendet ein Event-Objekt (e_type, payload) oder fertige Rohbytes."""
        self.__send_packet(self.__pack(my_message))

    def get_ccan_address(self):
        return self.__ccan_address

    def is_connected(self):
        return self.__is_connected

    def who_is_connected(self):
        if not self.is_connected():
            return None
        raise NotImplementedError(
            "who_is_connected() wird vom TCP-Server (noch) nicht unterstützt."
        )

    def mask_client(self, my_client):
        if not self.is_connected():
            return []
        raise NotImplementedError(
            "mask_client() wird vom TCP-Server (noch) nicht unterstützt."
        )

    def unmask_client(self, my_client):
        if not self.is_connected():
            return []
        raise NotImplementedError(
            "unmask_client() wird vom TCP-Server (noch) nicht unterstützt."
        )

    def disconnect(self):
        # Kein GOODBYE nötig: der Server gibt die Adresse beim Schließen der
        # Verbindung frei (handle_client_removal).
        if self.__is_connected:
            self.__close_socket()
            self.__is_connected = False
            self.__ccan_address = PlatformDefaults.INVALID_CCAN_ADDRESS

    def get_server_address(self):
        return self.__server_address

    # ------------------------------------------------------------------
    # Verbindungsaufbau
    # ------------------------------------------------------------------
    def __connect(self):
        self.__close_socket()
        try:
            sock = socket.create_connection(
                self.__server_address, timeout=self.CONNECT_TIMEOUT
            )
            self.__sock = sock
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            # Ab hier blockierend; Empfangs-Timeouts laufen über select().
            sock.settimeout(None)

            # Adressanfrage wie im TCPStandaloneClient:
            request = self.__handler.create_request()
            self.__send_packet(self.__pack(request))

            deadline = time.monotonic() + self.HANDSHAKE_TIMEOUT
            while True:
                data = self.__receive_event(self.__remaining(deadline))
                try:
                    answer = EventFactory.create_ccan_event_from_raw_bytes(
                                data=data,
                                timestamp=time.time(),
                            )
                except Exception:
                    pass
                if self.__handler.is_response(answer):
                    break
                # andere Events während des Handshakes werden verworfen
                # (wie im TCPStandaloneClient)

            address = self.__handler.get_address(answer)
        except (OSError, CCAN_Error) as e:  # TimeoutError ist ein OSError
            _LOGGER.debug("TCP-Connect fehlgeschlagen: %s", e)
            self.__close_socket()
            return False

        if address == PlatformDefaults.INVALID_CCAN_ADDRESS:
            self.__close_socket()
            return False

        requested = self.__requested_ccan_address
        if requested != PlatformDefaults.INVALID_CCAN_ADDRESS and requested != address:
            _LOGGER.warning(
                "Gewünschte CCAN-Adresse %s, der Server hat %s vergeben.",
                requested,
                address,
            )

        self.__ccan_address = address
        self.__is_connected = True
        return True

    # ------------------------------------------------------------------
    # Framing / Senden / Empfangen
    # ------------------------------------------------------------------
    @staticmethod
    def __pack(message) -> bytes:
        if isinstance(message, (bytes, bytearray, memoryview)):
            data = bytes(message)
            return struct.pack(TCPFraming.HEADER_FORMAT, len(data)) + data
        return TCPFraming.pack(message)

    @staticmethod
    def __remaining(deadline):
        if deadline is None:
            return None
        return max(0.0, deadline - time.monotonic())

    def __send_packet(self, packet: bytes):
        sock = self.__sock
        if sock is None:
            raise CCAN_Error(CCAN_ErrorCode.SERVER_NOT_REACHABLE, "Not connected.")
        try:
            with self.__send_lock:
                sock.sendall(packet)
        except OSError as e:
            raise self.__connection_lost(f"Sende-Fehler: {e}")

    def __extract_frame(self):
        """Holt einen vollständigen Frame aus dem Puffer, sonst None."""
        header_size = struct.calcsize(TCPFraming.HEADER_FORMAT)
        buf = self.__rx_buffer
        while len(buf) >= header_size:
            (length,) = struct.unpack_from(TCPFraming.HEADER_FORMAT, buf, 0)
            if len(buf) < header_size + length:
                return None
            data = bytes(buf[header_size : header_size + length])
            del buf[: header_size + length]
            if length == 0:
                continue  # Leer-Frames überspringen (wie TCPServerClient)
            return data
        return None

    def __receive_frame(self, timeout):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            frame = self.__extract_frame()
            if frame is not None:
                return frame

            sock = self.__sock
            if sock is None:
                raise CCAN_Error(CCAN_ErrorCode.SERVER_NOT_REACHABLE, "Not connected.")

            try:
                readable, _, _ = select.select(
                    [sock], [], [], self.__remaining(deadline)
                )
            except (OSError, ValueError) as e:
                raise self.__connection_lost(f"Empfangs-Fehler: {e}")
            if not readable:
                raise TimeoutError

            try:
                chunk = sock.recv(self.RECV_CHUNK_SIZE)
            except OSError as e:
                raise self.__connection_lost(f"Empfangs-Fehler: {e}")
            if not chunk:
                raise self.__connection_lost("Verbindung vom Server geschlossen")
            self.__rx_buffer.extend(chunk)

    def __receive_event(self, timeout):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            data = self.__receive_frame(self.__remaining(deadline))
            return data
            event = EventFactory.create_ccan_event_from_raw_bytes(
                data=data,
                timestamp=time.time(),
            )
            if event:
                return event
            _LOGGER.warning("Illegal event received! Skipping")

    # ------------------------------------------------------------------
    # Aufräumen
    # ------------------------------------------------------------------
    def __connection_lost(self, reason: str) -> CCAN_Error:
        self.__close_socket()
        self.__is_connected = False
        self.__ccan_address = PlatformDefaults.INVALID_CCAN_ADDRESS
        _LOGGER.error("TCP-Verbindung verloren: %s", reason)
        return CCAN_Error(CCAN_ErrorCode.SERVER_NOT_REACHABLE, reason)

    def __close_socket(self):
        sock, self.__sock = self.__sock, None
        self.__rx_buffer.clear()
        if sock is not None:
            try:
                # shutdown weckt einen evtl. in select() wartenden Thread auf
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            finally:
                sock.close()


# Optional, falls der Aufrufer-Code den Klassennamen nicht ändern soll:
# UDP_Client = TCP_Client