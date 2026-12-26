/**
 * Site settings applied by the real widget script, run against a fake API.
 */
const fs = require('fs');
const path = require('path');

const WIDGET = fs.readFileSync(path.join(__dirname, '../../src/widget/chatbot.js'), 'utf8');

const $ = (selector) => document.querySelector(selector);
const suggestions = () => [...document.querySelectorAll('.sitechat-suggestion')].map((b) => b.textContent);
const settle = async () => {
  for (let i = 0; i < 20; i++) await Promise.resolve();
};
const reply = (body, status = 200) => ({ ok: status < 400, status, json: async () => body });

/** Load the widget as a page visit would. */
async function visit({ config = {}, configStatus = 200, chat = reply({ answer: 'An answer' }) } = {}) {
  document.body.innerHTML = '';
  document.head.innerHTML = '<script src="http://api.test/widget/chatbot.js" data-site-id="s1" data-api-url="http://api.test"></script>';
  global.fetch = jest.fn(async (url) => {
    if (url.endsWith('/config')) return reply(config, configStatus);
    if (url.endsWith('/api/chat')) return chat;
    return reply({ triggers: [] });
  });
  new Function(WIDGET)();
  await settle();
}

async function say(text) {
  $('.sitechat-toggle').click();
  $('.sitechat-input').value = text;
  $('.sitechat-input-form').dispatchEvent(new Event('submit', { cancelable: true }));
  await settle();
}

beforeEach(() => jest.useFakeTimers({ doNotFake: ['queueMicrotask'] }));
afterEach(() => jest.useRealTimers());

const PROMPTS = [
  { text: 'Rye bread?', icon: '🍞', enabled: true },
  { text: 'Hidden', enabled: false },
  { text: '<b>Cakes?</b>' },
  { text: 'One too many' },
];

test('the owner\'s quick prompts replace the built-in ones', async () => {
  await visit({ config: { quick_prompts: { enabled: true, max_display: 2, prompts: PROMPTS } } });
  expect(suggestions()).toEqual(['🍞 Rye bread?', '<b>Cakes?</b>']);
});

test('the built-in prompts stay until the owner writes some, and can be turned off', async () => {
  await visit({ config: { quick_prompts: { enabled: true, prompts: [] } } });
  expect(suggestions()).toHaveLength(2);
  await visit({ config: { quick_prompts: { enabled: false, prompts: PROMPTS } } });
  expect(suggestions()).toEqual([]);
});

test('quick prompts can come back after an answer', async () => {
  await visit({ config: { quick_prompts: { enabled: true, show_after_response: true, prompts: PROMPTS } } });
  await say('Hello');
  expect(suggestions()).toContain('🍞 Rye bread?');
});

test('only web addresses are links in the sources', async () => {
  const sources = [
    { url: 'https://shop.example/a', title: 'Page <i>' },
    { url: 'doc://s1/d1', title: 'price list.pdf' },
    { url: 'javascript:alert(1)', title: 'Bad' },
  ];
  await visit({ chat: reply({ answer: 'An answer', sources }) });
  await say('Hello');
  const shown = [...document.querySelectorAll('.sitechat-source-link')];
  expect(shown.map((s) => s.textContent)).toEqual(['Page <i>', 'price list.pdf', 'Bad']);
  expect(shown.map((s) => s.getAttribute('href'))).toEqual(['https://shop.example/a', null, null]);
});

test('the widget is removed from a website the owner does not allow', async () => {
  await visit({ configStatus: 403 });
  expect($('.sitechat-toggle')).toBeNull();
});

test('a visitor over the message limit is asked to wait', async () => {
  await visit({ chat: reply({ detail: 'Too many' }, 429) });
  await say('Hello');
  expect($('.sitechat-messages').textContent).toContain('too quickly');
});
