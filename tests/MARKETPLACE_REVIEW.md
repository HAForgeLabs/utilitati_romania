# Marketplace review – v1.19.10b1
Baseline v1.19.9 (3ed75633ecda7a68459261a74ad3e1eaeb1a0a68), review: https://github.com/hacs/default/pull/17614#pullrequestreview-6557558054.

Offline regression command (Python 3.12 with aiohttp and certifi):
`python tests/test_marketplace_regressions.py -v`
These are isolated tests with simulated HA storage, transport and registry. They do not prove a live provider works.

## Required tests in Home Assistant before release
1. Input a test license value without applying: text entity state must stay empty, restart then press apply should request a new value. Never use a real license for screenshot/log. Apply the existing valid license only if required. Dashboard/card input stays masked. Existing recorder data from earlier versions is not automatically deleted.
2. myElectrica, ENGIE, Comprest: check customer sensor attributes have no email, phone or tax ID.
3. Download diagnostics (provider + global admin); check that none of the known user/contract/address/title values or raw tokens appears.
4. Force a refresh for Hidroelectrica, Apă Canal Sibiu and Apă Galați; verify no TLS error and no certificate verification bypass. Test Galați TLS from HA Terminal with the shipped CA intermediate and the system roots.
5. For each of the eight affected cookie providers, configure two authorized accounts in parallel. Compare location and invoices to each provider portal, reauth one account, refresh both; neither account's session may change the other.
6. Existing lifetime license and trial: check unchanged expiry/fingerprint/activation slots. Multiple refreshes plus restart in 24 h must use cache. Check a new test license separately; expired and revoked results must be enforced according to cache interval. Confirm no utility username in request. Existing v2 records are keyed by persistent installation fingerprint. Old username-only trials with no v2 record and no local cache cannot be associated without previously transmitted account identifiers; those cases need support review.
7. Rename a current e-bloc/E.ON entity, update from stable and restart twice; ID and history remain. For legacy IDs with persistent snapshot verify only unique_id changes, not entity_id. Missing snapshot means no guessing old entity IDs.
8. Start with credentials in options on stable (dedicated test entry). Beta migrates effective credentials to data; options retain unrelated fields. Change password through reauth, restart, refresh successfully. Check options save and reload as well as password input masking.
9. On an eligible test reading only, verify myElectrica notification after acceptance, no false failure. Do not send duplicate/incorrect readings.
10. Refresh Nova where PDF exists; verify extracted usage/amount unchanged and no event-loop blocking warning.
11. Verify README lists 28 registered providers and describes actual trial and license payload behavior.

Do not merge or publish stable until the test results and both original HACS/hassfest checks are green.
