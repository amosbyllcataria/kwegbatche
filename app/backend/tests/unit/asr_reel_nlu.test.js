// Vraies transcriptions du modèle fon affiné -> bonne intention.
const test = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const { analyzeForDialog } = require('../../src/ml/nlu.client');

const CASES = [
  ['sɛ caki atɔɔn dó koffi', 'transferer', 5000, 'Koffi'],
  ['tlansfɛɛ caki we ná Fatou', 'transferer', 2000, 'Fatou'],
  ['nabi solde ceɖɛ', 'consulter_solde'],
  ['nabysɔl cedɛ', 'consulter_solde'],
  ['nabi akwɛ un ɖó ɖò kɔn ce mɛ', 'consulter_solde'],
  ['frais ná sɛ caki wo dò amì ná ná abi wɛ', 'comprendre_frais', 10000],
  ['flɛ ná sɛ caki wo', 'comprendre_frais', 10000],
  ['ɛɛn', 'confirmer'],
  ['ɔ', 'confirmer'],
];

for (const [text, intent, amount, recipient] of CASES) {
  test(`transcription réelle « ${text} » -> ${intent}`, async () => {
    const r = await analyzeForDialog(text, 'fon');
    assert.equal(r.intent, intent);
    if (amount) assert.equal(r.slots.amount, amount);
    if (recipient) assert.equal(r.slots.recipient, recipient);
  });
}

test('service ASR réel : texte utilisé, puis repli mock si arrêté', async () => {
  const server = http.createServer((req, res) => {
    req.resume();
    req.on('end', () => {
      res.setHeader('Content-Type', 'application/json');
      res.end(JSON.stringify({ text: 'nabi solde ceɖɛ', lang: 'fon', confidence: 0.91 }));
    });
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const config = require('../../src/config');
  const saved = config.mlServices.asrUrl;
  config.mlServices.asrUrl = `http://127.0.0.1:${server.address().port}`;
  const { transcribeAudio } = require('../../src/ml/asr.client');
  try {
    const real = await transcribeAudio(Buffer.alloc(16), 'audio/webm', 'fon');
    assert.equal(real.text, 'nabi solde ceɖɛ');
    assert.equal(real.confidence, 0.91);
    assert.ok(!real.isMock);
    await new Promise((r) => server.close(r));
    const mock = await transcribeAudio(Buffer.alloc(16), 'audio/webm', 'fon');
    assert.equal(mock.isMock, true);
  } finally {
    config.mlServices.asrUrl = saved;
    if (server.listening) server.close();
  }
});

// Sorties réelles du service ASR sur les enregistrements de test (box, 25/11)
const REAL = [
  ['sɛ caki ɖokpo dó kofi nábi é nɔ sú', 'comprendre_frais'],
  ['nabi kpo nú mì ná akwɛ zizán', 'consulter_budget'],
  ['nabi sol ced', 'consulter_solde'],
  ['sɛ caki wedo fa to', 'transferer', 2000],
  ['fras ná sɛ caki wo do amì ná nábi wɛ', 'comprendre_frais', 10000],
  ['étɛ wú wɛ yé ɖe frɛs dó asi ce', 'comprendre_frais'],
  ['aan', 'confirmer'],
  ["est-ce que j'ai encore de l'agent", 'consulter_solde'],
];
for (const [text, intent, amount] of REAL) {
  test(`sortie ASR réelle « ${text} » -> ${intent}`, async () => {
    const r = await analyzeForDialog(text, 'fon');
    assert.equal(r.intent, intent);
    if (amount) assert.equal(r.slots.amount, amount);
  });
}
