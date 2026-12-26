/**
 * Lead capture in the real widget script, run against a fake API.
 */
const fs = require('fs');
const path = require('path');

const WIDGET = fs.readFileSync(path.join(__dirname, '../../src/widget/chatbot.js'), 'utf8');
const EMAIL = { collect_email: true, email_prompt: 'Where can we <b>reach</b> you?' };

let requests;
let leadStatus;

const $ = (selector) => document.querySelector(selector);
const settle = async () => {
  for (let i = 0; i < 20; i++) await Promise.resolve();
};
const sent = (suffix) => requests.filter((r) => r.url.endsWith(suffix)).map((r) => r.body);

/** Load the widget as a page visit would, with these lead capture settings. */
async function visit(leadCapture) {
  document.body.innerHTML = '';
  document.head.innerHTML = '<script src="http://api.test/widget/chatbot.js" data-site-id="s1" data-api-url="http://api.test"></script>';
  requests = [];
  leadStatus = 200;
  global.fetch = jest.fn(async (url, options = {}) => {
    requests.push({ url: String(url), body: options.body ? JSON.parse(options.body) : null });
    const reply = (body, status = 200) => ({ ok: status < 400, status, json: async () => body });
    if (url.endsWith('/config')) return reply({ lead_capture: leadCapture });
    if (url.endsWith('/availability')) return reply({ available: true });
    if (url.endsWith('/api/handoff')) return reply({ handoff_id: 'h1' });
    if (url.endsWith('/api/leads')) return reply({}, leadStatus);
    return reply({ answer: 'An answer', triggers: [] });
  });
  new Function(WIDGET)();
  await settle();
}

async function open() {
  $('.sitechat-toggle').click();
  await settle();
}

async function say(text) {
  $('.sitechat-input').value = text;
  $('.sitechat-input-form').dispatchEvent(new Event('submit', { cancelable: true }));
  await settle();
}

async function submitLead(values) {
  Object.entries(values).forEach(([name, value]) => {
    $(`.sitechat-lead-form [name=${name}]`).value = value;
  });
  $('.sitechat-lead-form').dispatchEvent(new Event('submit', { cancelable: true }));
  await settle();
}

const button = (text) => [...document.querySelectorAll('.sitechat-lead-form button')].find((b) => b.textContent === text);

beforeEach(() => {
  jest.useFakeTimers({ doNotFake: ['queueMicrotask'] });
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => jest.useRealTimers());

test('asks nothing when the site does not collect leads', async () => {
  await visit({ collect_email: false, collect_name: false, capture_timing: 'before_chat' });
  await open();
  await say('Hello');
  expect($('.sitechat-lead-form')).toBeNull();
  expect(sent('/api/chat')).toHaveLength(1);
});

test('before chat: a required email is asked for first, then saved', async () => {
  await visit({ ...EMAIL, email_required: true, collect_name: true, capture_timing: 'before_chat' });
  expect($('.sitechat-lead-form')).toBeNull();
  await open();

  expect($('.sitechat-lead-form p').textContent).toBe('Where can we <b>reach</b> you?');
  expect($('.sitechat-lead-form [name=email]').required).toBe(true);
  expect($('.sitechat-lead-form [name=name]').required).toBe(false);
  expect(button('Skip')).toBeUndefined();
  await say('Hello');
  expect(sent('/api/chat')).toHaveLength(0);

  await submitLead({ email: ' vera@example.com ', name: 'Vera' });
  expect(sent('/api/leads')).toEqual([
    expect.objectContaining({ site_id: 's1', email: 'vera@example.com', name: 'Vera', source: 'chat', website: null }),
  ]);
  expect($('.sitechat-lead-form')).toBeNull();
  await say('Hello');
  expect(sent('/api/chat')[0].session_id).toBe(sent('/api/leads')[0].session_id);
});

test('an optional form can be skipped and is not repeated on the next page', async () => {
  const settings = { ...EMAIL, capture_timing: 'before_chat' };
  await visit(settings);
  await open();
  button('Skip').click();
  await settle();
  await say('Hello');
  expect(sent('/api/leads')).toHaveLength(0);
  expect(sent('/api/chat')).toHaveLength(1);

  await visit(settings);
  await open();
  expect($('.sitechat-lead-form')).toBeNull();

  sessionStorage.clear(); // a later visit
  await visit(settings);
  await open();
  expect($('.sitechat-lead-form')).not.toBeNull();
});

test('someone who left their email is not asked again', async () => {
  const settings = { ...EMAIL, email_required: true, capture_timing: 'before_chat' };
  await visit(settings);
  await open();
  await submitLead({ email: 'vera@example.com' });
  sessionStorage.clear();
  await visit(settings);
  await open();
  expect($('.sitechat-lead-form')).toBeNull();
});

test('after messages: asks once enough messages were answered', async () => {
  await visit({ ...EMAIL, capture_timing: 'after_messages', messages_before_capture: 2 });
  await open();
  await say('One');
  expect($('.sitechat-lead-form')).toBeNull();
  await say('Two');
  expect($('.sitechat-lead-form')).not.toBeNull();
});

test('on handoff: asks first, then passes the details to the agent', async () => {
  await visit({ ...EMAIL, capture_timing: 'on_handoff' });
  await open();
  expect($('.sitechat-lead-form')).toBeNull();
  $('.sitechat-handoff-btn').click();
  $('.sitechat-handoff-btn').click();
  await settle();
  expect(sent('/api/handoff')).toHaveLength(0);

  await submitLead({ email: 'vera@example.com' });
  expect(sent('/api/leads')[0].source).toBe('handoff');
  expect(sent('/api/handoff')).toEqual([expect.objectContaining({ visitor_email: 'vera@example.com' })]);
});

test('a failed save keeps the form and what was typed', async () => {
  await visit({ ...EMAIL, email_required: true, capture_timing: 'before_chat' });
  await open();
  leadStatus = 429;
  await submitLead({ email: 'vera@example.com' });
  expect($('.sitechat-lead-error').textContent).toMatch(/try again/);
  expect($('.sitechat-lead-form [name=email]').value).toBe('vera@example.com');

  leadStatus = 200;
  await submitLead({});
  expect($('.sitechat-lead-form')).toBeNull();
});
