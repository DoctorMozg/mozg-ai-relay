from mz_relay.delivery import Outcome
from mz_relay.envelope import Status
from mz_relay.paths import Paths
from mz_relay.roster import Harness
from test_message_wake import PLANNER_PROOF, Rig


def test_only_authenticated_opencode_adapter_receives_planner_signal(relay_paths: Paths) -> None:
    rig = Rig(relay_paths, Harness.OPENCODE)
    with rig.daemon(
        board=True,
        notes=False,
        planner="carol",
        run_wake=False,
        run_delivery=False,
        outcome=Outcome.CONFIRMED,
    ) as operator:
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        rig.board_action(operator, "move", id=ticket, state="review")
        delivery = {"socket": "opencode-route"}
        with rig.client("opencode") as adapter:
            rig.register(adapter, "carol", delivery=delivery)
            rig.running._reconcile_board_signals()
            assert not rig.running._store.sent_by("relay-board")

        with rig.client("opencode") as adapter:
            rig.register(adapter, "carol", delivery=delivery, orchestrator_credential=PLANNER_PROOF)
            rig.running._reconcile_board_signals()  # Complete the prior unauthorized scan.
            rig.running._reconcile_board_signals()
            rig.running._engine.run_once(Harness.OPENCODE)
            [signal] = rig.running._store.sent_by("relay-board")
            assert signal.status is Status.DELIVERED
            assert signal.envelope.to == "carol"
            assert signal.envelope.body.startswith(f"planner-notice:{ticket}:")


def test_comment_refreshes_planner_notice_without_changing_ticket_version(
    relay_paths: Paths,
) -> None:
    rig = Rig(relay_paths, Harness.OPENCODE)
    with rig.daemon(
        board=True, notes=False, planner="carol", run_wake=False, run_delivery=False
    ) as operator:
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        with rig.client("mcp") as planner, rig.client("mcp") as author:
            proof = {"orchestrator_credential": PLANNER_PROOF}
            token = rig.register(planner, "carol", **proof)
            request = {"token": token, "tool": "board_planner_notices", **proof}
            notices = planner.call("ext_call", request)["notices"]
            assert isinstance(notices, list)
            [before] = notices
            planner.call(
                "ext_call",
                {
                    "token": token,
                    "tool": "board_planner_ack",
                    "args": {"ticket_id": ticket, "id": before["id"]},
                    **proof,
                },
            )
            assert planner.call("ext_call", request)["notices"] == []
            author.call(
                "ext_call",
                {
                    "token": rig.register(author),
                    "tool": "board_comment",
                    "args": {"id": ticket, "comment": "New test evidence"},
                },
            )
            notices = planner.call("ext_call", request)["notices"]
            assert isinstance(notices, list)
            [after] = notices
            assert after["id"] != before["id"]
            assert after["version"] == before["version"]
            assert after["ready_generation"] == before["ready_generation"]


def test_online_adapter_yields_to_an_inflight_offline_wake(relay_paths: Paths) -> None:
    rig = Rig(relay_paths, Harness.OPENCODE)
    with rig.daemon(
        board=True, notes=False, planner="carol", run_wake=False, run_delivery=False
    ) as operator:
        rig.board_action(operator, "create_project", name="work", zone="personal")
        rig.board_ticket()
        worker = rig.running._wake_roster.current().get("carol")
        [operation] = rig.running._board_wake_page(worker, None).operations
        store = rig.running._store
        assert store.wakes.claim_board("carol", operation, rig.clock.now(), None)
        with rig.client("opencode") as adapter:
            rig.register(
                adapter,
                "carol",
                delivery={"socket": "opencode-route"},
                orchestrator_credential=PLANNER_PROOF,
            )
            rig.running._reconcile_board_signals()
            assert not store.sent_by("relay-board")
            store.wakes.cancel_board_before_spawn("carol", operation)
            rig.running._reconcile_board_signals()
            rig.running._reconcile_board_signals()
            assert len(store.sent_by("relay-board")) == 1
