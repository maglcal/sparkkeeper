import sys, json, asyncio
sys.path.insert(0, "app")
from core.douyin.session import ENGINE, open_browser

TEST = """async () => {
  const out = {};
  const alg = {name: 'RSA-OAEP', modulusLength: 2048, publicExponent: new Uint8Array([1,0,1]), hash: 'SHA-256'};
  try {
    const kp = await crypto.subtle.generateKey(alg, true, ['encrypt','decrypt']);
    out.rsa_oaep_generate = 'OK';
    out.rsa_encrypt = typeof (await crypto.subtle.encrypt(alg, kp.publicKey, new TextEncoder().encode('test')));
  } catch (e) { out.rsa_oaep_generate = e.name + ': ' + String(e.message).slice(0,120); }
  try {
    const k = await crypto.subtle.generateKey({name:'AES-GCM', length:256}, true, ['encrypt','decrypt']);
    out.aes_gcm = 'OK';
  } catch (e) { out.aes_gcm = e.name; }
  try {
    await crypto.subtle.digest('SHA-256', new Uint8Array([1,2,3]));
    out.sha256 = 'OK';
  } catch (e) { out.sha256 = e.name; }
  try {
    await crypto.subtle.exportKey('jwk', (await crypto.subtle.generateKey({name:'ECDSA', namedCurve:'P-256'}, true, ['sign','verify'])).publicKey);
    out.ecdsa_p256 = 'OK';
  } catch (e) { out.ecdsa_p256 = e.name + ': ' + String(e.message).slice(0,80); }
  return out;
}"""

with open_browser("obscura-probe", headless=False, wait=0) as ctx:
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto("https://www.douyin.com/jingxuan", wait_until="domcontentloaded", timeout=45000)
    result = page.evaluate(TEST)

print(f"ENGINE={ENGINE}")
print(json.dumps(result, ensure_ascii=False, indent=1))
