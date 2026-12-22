"""START_FEDERATED_RUN is routed to _start_federated_run_flower or _start_federated_run_flnet by
communicationEngine; the Flower path end to end with a fake lifecycle."""
import time
from unittest.mock import Mock
from typing import Any

import pytest

from pyfedappwrap.engine.enums.test_embed_states import RunType, WebsocketMessageTypes
from pyfedappwrap.engine.runtime_lifecycle import EngineLifecycle
from pyfedappwrap.engine.service.socket.messages.base import BaseSocketMessage
from pyfedappwrap.engine.service.socket.messages.federated import FederatedTestRunCreateDTO
from pyfedappwrap.engine.worker import federated_worker_manager
from pyfedappwrap.engine.worker.federated_worker_manager import FederatedWorkerManager
from pyfedappwrap.learning.federated.flower_app import FlowerApp
from tests.flower_tls import generate_run_tls


class _RecordingWsClient:
    def __init__(self):
        self.messages = []
        self.manager = None
        # (success, error) answers the "platform" gives to SuperNode key requests, in order;
        # None leaves a request unanswered.
        self.registration_answers: list = []

    def register(self, observer):
        pass

    def send(self, message):
        self.messages.append(message)
        if message.type == WebsocketMessageTypes.FLOWER_SUPERNODE_KEY and self.registration_answers:
            answer = self.registration_answers.pop(0)
            if answer is not None:
                success, error = answer
                self.manager._on_supernode_registered({
                    "requestId": message.message.request_id, "success": success, "error": error})

    def statuses(self) -> list[str]:
        return [m.message.status for m in self.messages if hasattr(m.message, "status")]

    def of_type(self, message_type) -> list:
        return [m.message for m in self.messages if m.type == message_type]


class _FakeFlowerRunLifecycle:
    instances: list["_FakeFlowerRunLifecycle"] = []

    def __init__(self, flower_app):
        self.flower_app = flower_app
        self.aggregator_result: tuple[bool, Any] = (True, None)
        self.client_calls: list[dict] = []
        self.report_running_was_called = False
        self.aggregator_kwargs: dict = {}
        self.registered: list = []
        self.register_error = None
        self.saved_model = None
        self.client_error = None
        self.run_ended = False
        _FakeFlowerRunLifecycle.instances.append(self)

    def end_client_run(self):
        self.run_ended = True

    def wait_until_client_done(self):
        return self.client_error

    def saved_model_path(self):
        return self.saved_model

    def run_as_aggregator(self, *, report_running=None, on_result=None, **kwargs):
        self.aggregator_kwargs = kwargs
        if report_running:
            report_running()
            self.report_running_was_called = True
        if on_result:
            on_result(*self.aggregator_result)
        self.superlink_stopped = True
        return self.aggregator_result

    def start_as_client(self, **kwargs):
        self.client_calls.append(kwargs)

    def register_supernode(self, public_key, *, name=None):
        self.registered.append((public_key, name))
        if self.register_error:
            raise self.register_error


@pytest.fixture(autouse=True)
def fake_lifecycle(monkeypatch):
    _FakeFlowerRunLifecycle.instances = []
    monkeypatch.setattr(federated_worker_manager, "FlowerRunLifecycle", _FakeFlowerRunLifecycle)
    yield _FakeFlowerRunLifecycle


def make_manager(ws_client=None, flower_app=None):
    ws_client = ws_client or _RecordingWsClient()
    manager = FederatedWorkerManager(ws_client, EngineLifecycle())
    ws_client.manager = manager
    manager.available_flower_app = flower_app if flower_app is not None else FlowerApp()
    return manager


def aggregator_run_dto(**overrides):
    payload = {
        "id": 1,
        "communicationEngine": "FLOWER",
        "participants": [{"participantId": "platform", "role": "AGGREGATOR"}],
    }
    payload.update(overrides)
    return FederatedTestRunCreateDTO.model_validate(payload)


def client_run_dto(**overrides):
    payload = {
        "id": 2,
        "communicationEngine": "FLOWER",
        "participants": [{"participantId": "clinic-1", "role": "CLIENT"}],
        "config": {"superlinkAddress": "platform.example:8000"},
    }
    payload.update(overrides)
    return FederatedTestRunCreateDTO.model_validate(payload)


def _run_tls_config():
    tls = generate_run_tls(["platform.example", "127.0.0.1"])
    return tls, {"caCertificate": tls.ca_certificate,
                 "superlinkCertificate": tls.superlink_certificate,
                 "superlinkPrivateKey": tls.superlink_private_key}


def test_a_flower_tagged_aggregator_run_starts_the_superlink_and_reports_finished():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(aggregator_run_dto(config=_run_tls_config()[1]),
                                        RunType.FEDERATED_RUN)

    assert ws_client.statuses() == ["STARTED", "RUNNING", "FINISHED"]
    assert _FakeFlowerRunLifecycle.instances[0].report_running_was_called


def test_an_aggregator_run_serves_the_certificates_learning_apis_generated():
    tls, config = _run_tls_config()
    manager = make_manager(_RecordingWsClient())

    manager._start_federated_run_flower(aggregator_run_dto(config=config), RunType.FEDERATED_RUN)

    kwargs = _FakeFlowerRunLifecycle.instances[0].aggregator_kwargs
    assert kwargs["ssl_ca_certfile"].name == "ca.crt"
    assert kwargs["ssl_ca_certfile"].read_text() == tls.ca_certificate
    assert kwargs["ssl_certfile"].name == "server.pem"
    assert kwargs["ssl_certfile"].read_text() == tls.superlink_certificate
    assert kwargs["ssl_keyfile"].name == "server.key"


def test_a_test_run_aggregator_without_certificates_runs_insecure():
    manager = make_manager(_RecordingWsClient())

    manager._start_federated_run_flower(aggregator_run_dto(), RunType.FEDERATED_TEST_RUN)

    kwargs = _FakeFlowerRunLifecycle.instances[0].aggregator_kwargs
    assert kwargs["ssl_certfile"] is None
    assert kwargs["ssl_keyfile"] is None
    assert kwargs["ssl_ca_certfile"] is None


def test_an_aggregator_run_with_incomplete_certificates_fails_without_starting():
    _, config = _run_tls_config()
    del config["superlinkPrivateKey"]
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(aggregator_run_dto(config=config), RunType.FEDERATED_RUN)

    assert ws_client.statuses() == ["STARTED", "ERROR"]
    assert "Incomplete Flower certificates" in ws_client.messages[-1].message.error
    assert _FakeFlowerRunLifecycle.instances == []


def test_an_aggregator_run_with_mismatched_certificates_fails_without_starting():
    _, config = _run_tls_config()
    config["caCertificate"] = _run_tls_config()[1]["caCertificate"]
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(aggregator_run_dto(config=config), RunType.FEDERATED_RUN)

    assert ws_client.statuses() == ["STARTED", "ERROR"]
    assert "Unusable Flower certificates" in ws_client.messages[-1].message.error


def test_an_aggregator_run_that_fails_reports_error_with_the_failure_reason():
    manager = make_manager()
    _FakeFlowerRunLifecycle.instances  # ensure list exists before monkeypatch instantiation
    ws_client = manager.ws_client

    def failing_init(flower_app):
        lc = _FakeFlowerRunLifecycle(flower_app)
        lc.aggregator_result = (False, "No heartbeat received from the task")
        return lc

    import pyfedappwrap.engine.worker.federated_worker_manager as m
    m.FlowerRunLifecycle = failing_init

    manager._start_federated_run_flower(aggregator_run_dto(), RunType.FEDERATED_TEST_RUN)

    finish = ws_client.messages[-1].message
    assert finish.status == "ERROR"
    assert finish.error == "No heartbeat received from the task"


def test_a_flower_tagged_client_run_starts_the_supernode_and_finishes_once_it_is_done():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(client_run_dto(), RunType.FEDERATED_TEST_RUN)

    assert ws_client.statuses() == ["STARTED", "RUNNING", "FINISHED"]
    lifecycle = _FakeFlowerRunLifecycle.instances[0]
    assert lifecycle.client_calls == [{
        "superlink_address": "platform.example:8000",
        "root_certificates": None,
        "auth_private_key": None,
    }]


def _client_lifecycle(**attributes):
    def create(flower_app):
        lifecycle = _FakeFlowerRunLifecycle(flower_app)
        for name, value in attributes.items():
            setattr(lifecycle, name, value)
        return lifecycle
    return create


def test_a_client_whose_supernode_fails_reports_error(monkeypatch):
    monkeypatch.setattr(federated_worker_manager, "FlowerRunLifecycle",
                        _client_lifecycle(client_error="flower-supernode exited with code 1"))
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(client_run_dto(), RunType.FEDERATED_TEST_RUN)

    finish = ws_client.messages[-1].message
    assert finish.status == "ERROR"
    assert finish.error == "flower-supernode exited with code 1"


def test_the_platforms_end_of_the_run_reaches_the_running_supernode():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)
    manager._flower_client = lifecycle = _FakeFlowerRunLifecycle(FlowerApp())

    manager.update(BaseSocketMessage(type=WebsocketMessageTypes.FLOWER_RUN_ENDED, message={},
                                     runType=RunType.FEDERATED_RUN))

    assert lifecycle.run_ended


def test_the_end_of_a_run_before_the_supernode_started_is_remembered():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager.update(BaseSocketMessage(type=WebsocketMessageTypes.FLOWER_RUN_ENDED, message={},
                                     runType=RunType.FEDERATED_RUN))
    manager._start_federated_run_flower(client_run_dto(), RunType.FEDERATED_TEST_RUN)

    # The run is over: the SuperNode doesn't start, and the clinic finished its part.
    assert all(not lc.client_calls for lc in _FakeFlowerRunLifecycle.instances)
    assert ws_client.statuses() == ["STARTED", "FINISHED"]


def test_the_end_of_a_run_during_the_registration_stops_it_and_finishes(fast_registration):
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)
    sent = ws_client.send

    def send(message):
        sent(message)
        if message.type == WebsocketMessageTypes.FLOWER_SUPERNODE_KEY:
            manager.update(BaseSocketMessage(type=WebsocketMessageTypes.FLOWER_RUN_ENDED,
                                             message={}, runType=RunType.FEDERATED_RUN))

    ws_client.send = send
    manager._start_federated_run_flower(tls_client_run_dto(), RunType.FEDERATED_RUN)

    assert len(ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_KEY)) == 1
    assert _FakeFlowerRunLifecycle.instances == []
    assert ws_client.statuses() == ["STARTED", "FINISHED"]


def test_a_client_run_is_reachable_for_the_end_of_the_run_only_while_it_runs(monkeypatch):
    manager = make_manager()
    seen = []

    class Recording(_FakeFlowerRunLifecycle):
        def wait_until_client_done(self):
            seen.append(manager._flower_client)
            return None
    monkeypatch.setattr(federated_worker_manager, "FlowerRunLifecycle", Recording)

    manager._start_federated_run_flower(client_run_dto(), RunType.FEDERATED_TEST_RUN)

    assert seen == [_FakeFlowerRunLifecycle.instances[0]]
    assert manager._flower_client is None


def test_a_finished_flower_run_is_no_longer_an_active_run():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._handle_start(client_run_dto().model_dump(by_alias=True),
                          run_type=RunType.FEDERATED_TEST_RUN)
    _wait_for(lambda: ws_client.statuses()[-1:] == ["FINISHED"])

    _wait_for(lambda: manager._active_runs == {})


def test_a_client_run_with_a_provisioned_ca_certificate_writes_it_locally_and_uses_it():
    ws_client = _RecordingWsClient()
    ws_client.registration_answers = [(True, None)]
    manager = make_manager(ws_client)
    run_dto = client_run_dto(config={
        "superlinkAddress": "platform.example:8000",
        "caCertificate": "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n",
    })

    manager._start_federated_run_flower(run_dto, RunType.FEDERATED_RUN)

    lifecycle = _FakeFlowerRunLifecycle.instances[0]
    [call] = lifecycle.client_calls
    assert call["root_certificates"].name == "ca.crt"
    assert call["root_certificates"].read_text() == run_dto.config.ca_certificate


def test_a_client_run_with_no_provisioned_superlink_address_reports_error():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(client_run_dto(config={}), RunType.FEDERATED_RUN)

    finish = ws_client.messages[-1].message
    assert finish.status == "ERROR"
    assert "superlink_address" in finish.error.lower() or "superlinkaddress" in finish.error.lower() \
        or "SuperLink address" in finish.error


def test_no_flower_app_registered_reports_error():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client, flower_app=None)
    manager.available_flower_app = None

    manager._start_federated_run_flower(aggregator_run_dto(), RunType.FEDERATED_RUN)

    assert ws_client.statuses() == ["STARTED", "ERROR"]


def test_more_or_fewer_than_one_participant_reports_error():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)
    run_dto = aggregator_run_dto(participants=[
        {"participantId": "platform", "role": "AGGREGATOR"},
        {"participantId": "clinic-1", "role": "CLIENT"},
    ])

    manager._start_federated_run_flower(run_dto, RunType.FEDERATED_RUN)

    finish = ws_client.messages[-1].message
    assert finish.status == "ERROR"
    assert "exactly one participant" in finish.error


def test_the_default_communication_engine_still_routes_to_the_fl_net_path(monkeypatch):
    """Backward compatibility: a message with no communicationEngine field at all (every
    existing FL-Net tool/sender) must still take the FL-Net path, never the Flower one."""
    calls = []
    monkeypatch.setattr(FederatedWorkerManager, "_start_federated_run_flnet",
                        lambda self, *a, **k: calls.append(("flnet", a, k)))
    monkeypatch.setattr(FederatedWorkerManager, "_start_federated_run_flower",
                        lambda self, *a, **k: calls.append(("flower", a, k)))
    manager = make_manager()
    manager.upload_client = None

    message = {"id": 99, "participants": [{"participantId": "p", "role": "AGGREGATOR"}]}
    manager._handle_start(message, run_type=RunType.FEDERATED_RUN)

    assert len(calls) == 1
    assert calls[0][0] == "flnet"


CA_PEM = "-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n"


def tls_client_run_dto():
    return client_run_dto(config={"superlinkAddress": "platform.example:8000", "caCertificate": CA_PEM})


@pytest.fixture
def fast_registration(monkeypatch):
    monkeypatch.setattr(federated_worker_manager, "SUPERNODE_REGISTRATION_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(federated_worker_manager, "SUPERNODE_REGISTRATION_TIMEOUT_SECONDS", 0.5)


def test_a_tls_client_registers_its_supernode_key_before_starting_and_uses_its_private_key():
    ws_client = _RecordingWsClient()
    ws_client.registration_answers = [(True, None)]
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(tls_client_run_dto(), RunType.FEDERATED_RUN)

    [request] = ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_KEY)
    assert request.public_key.startswith("ecdsa-sha2-nistp384 ")
    [call] = _FakeFlowerRunLifecycle.instances[0].client_calls
    assert b"OPENSSH PRIVATE KEY" in call["auth_private_key"].read_bytes()
    assert ws_client.statuses() == ["STARTED", "RUNNING", "FINISHED"]
    assert manager._pending_registrations == {}


def test_a_tls_client_keeps_asking_while_the_aggregator_is_not_ready(fast_registration):
    ws_client = _RecordingWsClient()
    ws_client.registration_answers = [(False, "The SuperLink of this run is not running yet"),
                                      None, (True, None)]
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(tls_client_run_dto(), RunType.FEDERATED_RUN)

    requests = ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_KEY)
    assert len(requests) == 3
    # One request id for the whole registration, so a late answer still matches.
    assert len({r.request_id for r in requests}) == 1
    assert _FakeFlowerRunLifecycle.instances[0].client_calls[0]["auth_private_key"] is not None


def test_a_tls_client_that_is_never_registered_fails_without_starting_its_supernode(fast_registration):
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(tls_client_run_dto(), RunType.FEDERATED_RUN)

    assert _FakeFlowerRunLifecycle.instances == []
    assert ws_client.statuses() == ["STARTED", "ERROR"]
    assert "not registered" in ws_client.messages[-1].message.error


def test_a_test_run_client_without_a_ca_certificate_skips_registration():
    """A test run without certificates: its SuperLink runs insecure, without SuperNode auth."""
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(client_run_dto(), RunType.FEDERATED_TEST_RUN)

    assert ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_KEY) == []
    [call] = _FakeFlowerRunLifecycle.instances[0].client_calls
    assert call["auth_private_key"] is None


def test_a_training_aggregator_without_certificates_fails_without_starting():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(aggregator_run_dto(), RunType.FEDERATED_RUN)

    assert _FakeFlowerRunLifecycle.instances == []
    assert ws_client.statuses() == ["STARTED", "ERROR"]
    assert "No Flower certificates for this training" in ws_client.messages[-1].message.error


def test_a_training_client_without_a_ca_certificate_fails_without_starting():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager._start_federated_run_flower(client_run_dto(), RunType.FEDERATED_RUN)

    assert _FakeFlowerRunLifecycle.instances == []
    assert ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_KEY) == []
    assert ws_client.statuses() == ["STARTED", "ERROR"]
    assert "No CA certificate for the platform's SuperLink" in ws_client.messages[-1].message.error


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def test_the_aggregator_registers_a_clinic_key_and_answers_success():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)
    aggregator = _FakeFlowerRunLifecycle(FlowerApp())
    manager._flower_aggregator = aggregator

    manager.update(_event(WebsocketMessageTypes.FLOWER_SUPERNODE_KEY, {
        "requestId": "r1", "publicKey": "ecdsa-sha2-nistp384 AAAA", "name": "clinic-1"}))

    _wait_for(lambda: ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_REGISTERED))
    [answer] = ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_REGISTERED)
    assert (answer.request_id, answer.success) == ("r1", True)
    assert aggregator.registered == [("ecdsa-sha2-nistp384 AAAA", "clinic-1")]


def test_the_aggregator_answers_failure_while_no_superlink_is_running():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)

    manager.update(_event(WebsocketMessageTypes.FLOWER_SUPERNODE_KEY, {
        "requestId": "r1", "publicKey": "ecdsa-sha2-nistp384 AAAA"}))

    _wait_for(lambda: ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_REGISTERED))
    [answer] = ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_REGISTERED)
    assert answer.success is False
    assert answer.error


def test_the_aggregator_answers_failure_when_registering_fails_unexpectedly():
    ws_client = _RecordingWsClient()
    manager = make_manager(ws_client)
    aggregator = _FakeFlowerRunLifecycle(FlowerApp())
    aggregator.register_error = OSError("disk full")
    manager._flower_aggregator = aggregator

    manager.update(_event(WebsocketMessageTypes.FLOWER_SUPERNODE_KEY, {
        "requestId": "r1", "publicKey": "ecdsa-sha2-nistp384 AAAA"}))

    _wait_for(lambda: ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_REGISTERED))
    [answer] = ws_client.of_type(WebsocketMessageTypes.FLOWER_SUPERNODE_REGISTERED)
    assert answer.success is False
    assert answer.error == "OSError: disk full"


def _event(message_type, message):
    return BaseSocketMessage.model_validate({
        "type": message_type.value, "runType": "FEDERATED_RUN", "message": message})


# --- Uploading the aggregator's model ---

class _RecordingUploadClient:
    def __init__(self, error=None):
        self.uploads: list[dict] = []
        self.error = error

    def upload_model_file(self, *, run_id, name, file_path):
        if self.error:
            raise self.error
        self.uploads.append({"run_id": run_id, "name": name, "file_path": file_path})


def _aggregator_saving(path):
    def init(flower_app):
        lc = _FakeFlowerRunLifecycle(flower_app)
        lc.saved_model = path
        return lc
    return init


def test_the_aggregator_uploads_the_saved_model_before_reporting_finished(monkeypatch, tmp_path):
    model = tmp_path / "final_model.npz"
    monkeypatch.setattr(federated_worker_manager, "FlowerRunLifecycle", _aggregator_saving(model))
    manager = make_manager()
    upload_client = _RecordingUploadClient()

    manager._start_federated_run_flower(aggregator_run_dto(), RunType.FEDERATED_TEST_RUN, upload_client)

    assert upload_client.uploads == [{"run_id": 1, "name": "final_model.npz", "file_path": str(model)}]
    assert manager.ws_client.statuses()[-1] == "FINISHED"


def test_a_failed_model_upload_fails_the_aggregator_run(monkeypatch, tmp_path):
    model = tmp_path / "final_model.npz"
    monkeypatch.setattr(federated_worker_manager, "FlowerRunLifecycle", _aggregator_saving(model))
    manager = make_manager()

    manager._start_federated_run_flower(aggregator_run_dto(), RunType.FEDERATED_TEST_RUN,
                                        _RecordingUploadClient(error=ConnectionError("refused")))

    finish = manager.ws_client.messages[-1].message
    assert finish.status == "ERROR"
    assert "final_model.npz" in finish.error and "refused" in finish.error


def test_a_saved_model_without_an_upload_client_fails_the_aggregator_run(monkeypatch, tmp_path):
    model = tmp_path / "final_model.npz"
    monkeypatch.setattr(federated_worker_manager, "FlowerRunLifecycle", _aggregator_saving(model))
    manager = make_manager()

    manager._start_federated_run_flower(aggregator_run_dto(), RunType.FEDERATED_TEST_RUN)

    finish = manager.ws_client.messages[-1].message
    assert finish.status == "ERROR"
    assert "final_model.npz" in finish.error


def test_an_aggregator_run_without_a_saved_model_uploads_nothing():
    manager = make_manager()
    upload_client = _RecordingUploadClient()

    manager._start_federated_run_flower(aggregator_run_dto(), RunType.FEDERATED_TEST_RUN, upload_client)

    assert upload_client.uploads == []
    assert manager.ws_client.statuses()[-1] == "FINISHED"


def test_a_flower_start_message_hands_the_execution_upload_client_to_the_flower_path(monkeypatch):
    manager = make_manager()
    scoped = _RecordingUploadClient()
    manager.upload_client = Mock(for_execution=Mock(return_value=scoped))
    started = []
    monkeypatch.setattr(manager, "_start_federated_run_flower",
                        lambda run_dto, run_type, upload_client: started.append(upload_client))

    manager._handle_start(aggregator_run_dto().model_dump(by_alias=True), run_type=RunType.FEDERATED_RUN)
    for thread in list(manager._active_runs.values()):
        thread.join(timeout=5)

    assert started == [scoped]


def test_the_aggregator_reports_its_end_once_and_before_the_superlink_stops(monkeypatch, tmp_path):
    model = tmp_path / "final_model.npz"
    monkeypatch.setattr(federated_worker_manager, "FlowerRunLifecycle", _aggregator_saving(model))
    manager = make_manager()
    statuses_when_uploading = []

    class _UploadClient(_RecordingUploadClient):
        def upload_model_file(self, **kwargs):
            statuses_when_uploading.append(list(manager.ws_client.statuses()))
            super().upload_model_file(**kwargs)

    sent = manager.ws_client.send

    def send(message):
        if getattr(message.message, "status", None) == "FINISHED":
            assert not getattr(_FakeFlowerRunLifecycle.instances[-1], "superlink_stopped", False)
        sent(message)

    manager.ws_client.send = send
    manager._start_federated_run_flower(aggregator_run_dto(), RunType.FEDERATED_TEST_RUN, _UploadClient())

    assert "FINISHED" not in statuses_when_uploading[0]
    assert manager.ws_client.statuses().count("FINISHED") == 1
