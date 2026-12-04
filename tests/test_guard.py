from discord_ai.guard import disallowed_links, link_allowed, mask_secrets

EVM_KEY = "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318"
SEED = "abandon ability able about above absent absorb abstract absurd abuse access accident"
SOL_SIG = "5" + "K" * 86  # 87 chars of base58


def test_pem_masked_with_warning():
    r = mask_secrets("key:\n-----BEGIN EC PRIVATE KEY-----\nMHcCAQEE\n-----END EC PRIVATE KEY-----\nthanks")
    assert "MHcCAQEE" not in r.text and r.warn


def test_key_value_secret():
    r = mask_secrets("api_key = AbCdEf1234567890xyz and secret: Zz99887766554433aa")
    assert "AbCdEf1234567890xyz" not in r.text and "Zz99887766554433aa" not in r.text
    assert r.warn


def test_seed_phrase_numbered_list():
    numbered = " ".join(f"{i+1}. {w}" for i, w in enumerate(SEED.split()))
    r = mask_secrets(f"my wallet words are {numbered} pls help")
    assert "abandon" not in r.text and "accident" not in r.text and r.warn
    assert "pls help" in r.text


def test_normal_sentence_not_seed():
    r = mask_secrets("I tried to install the bot again but it still fails with a docker error")
    assert r.text.startswith("I tried") and not r.warn


def test_bare_hex_key_near_key_words_warns():
    r = mask_secrets(f"my private key is {EVM_KEY}")
    assert EVM_KEY not in r.text and r.warn


def test_bare_hex_without_context_masked_quietly():
    r = mask_secrets(f"got this value {EVM_KEY} in the log")
    assert EVM_KEY not in r.text and not r.warn and r.ambiguous == 1


def test_0x_tx_hash_kept():
    r = mask_secrets(f"tx 0x{EVM_KEY} failed")
    assert EVM_KEY in r.text and not r.warn


def test_url_contents_kept():
    url = f"https://solscan.io/tx/{SOL_SIG}"
    r = mask_secrets(f"see {url}")
    assert url in r.text


def test_solana_keypair_array():
    arr = "[" + ",".join(str(i % 256) for i in range(64)) + "]"
    r = mask_secrets(f"my id.json is {arr}")
    assert arr not in r.text and r.warn


def test_link_allowlist():
    allow = ["hummingbot.org", "github.com/hummingbot"]
    assert link_allowed("https://hummingbot.org/installation/", allow)
    assert link_allowed("https://docs.hummingbot.org/x", allow)
    assert link_allowed("https://github.com/hummingbot/condor/issues/1", allow)
    assert not link_allowed("https://github.com/evil/condor", allow)
    assert not link_allowed("https://hummingbot.org.evil.com/", allow)
    assert disallowed_links("go to http://phish.io/x now", allow) == ["http://phish.io/x"]
