r"""
Wrapper entrypoint (`automate_crm.py`) -> Delegates to `superleap_daemon.py`
so both `python superleap_daemon.py` and `python automate_crm.py` run the
unified 3-Loop DPDP-compliant SuperLeap Daemon.
"""

from superleap_daemon import (  # noqa: F401
    DispositionPayload,
    CallOutcome,
    ConnectedSubDisposition,
    NotConnectedSubDisposition,
    NotConnectedReason,
    compute_next_dnp,
    extract_disposition_from_input,
    parse_text_note,
    parse_voice_note,
    fill_superleap_form,
    push_to_sheets,
    main,
)

if __name__ == "__main__":
    main()
