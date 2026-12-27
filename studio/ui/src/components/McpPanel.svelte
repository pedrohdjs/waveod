<!--
  The MCP server (lib/mcp.svelte.ts), over every screen above the status bar: its switch, the address and port other
  programs connect to, what they may do, and what they saved, each write with its way back.
-->
<script lang="ts">
  import Icon from './Icon.svelte';
  import { mcp } from '../lib/mcp.svelte';
  import { studio } from '../lib/store.svelte';
  import { t, type MsgKey } from '../lib/i18n.svelte';
  import type { McpAccess, McpChange } from '../lib/types';

  const st = $derived(mcp.st);
  const command = $derived(st ? `claude mcp add --transport http --scope user waveod ${st.url}` : '');
  const ACCESS: McpAccess[] = ['read', 'edit', 'save'];
  const SHOWN = 3;                          // items named per write; the rest are counted

  const changes = $derived(studio.link?.mcp?.changes);
  let seen: number | undefined;
  $effect(() => {                           // a write while the panel is open: the list again
    if (changes !== seen && seen !== undefined && !mcp.busy) void mcp.read();
    seen = changes;
  });

  const when = (iso: string) => new Date(iso).toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short' });
  const what = (c: McpChange) => {
    const s = c.items.slice(0, SHOWN).map((i) => `${t(`mcp.kind_${i.kind}` as MsgKey)} ${i.label}`.trim()).join(', ');
    return c.items.length > SHOWN ? `${s} ${t('mcp.more', { n: c.items.length - SHOWN })}` : s;
  };

  let copied = $state('');
  async function copy(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      copied = text;
      setTimeout(() => { if (copied === text) copied = ''; }, 1500);
    } catch { /* the text can be selected by hand */ }
  }
  function port(e: Event & { currentTarget: HTMLInputElement }) {
    const n = Number(e.currentTarget.value);
    if (st && n !== st.port) void mcp.set(st.on, n);
  }
  function key(e: KeyboardEvent) {
    e.stopPropagation();                    // Delete in the port field is not the chain's
    if (e.key === 'Escape') mcp.open = false;
  }
  function take(node: HTMLElement) { node.focus(); }
</script>

{#snippet line(text: string)}
  <div class="line">
    <code>{text}</code>
    <button class="ghost" onclick={() => void copy(text)}><Icon name="copy" size={14} stroke={2} /> {t(copied === text ? 'mcp.copied' : 'mcp.copy')}</button>
  </div>
{/snippet}

<div class="panel" role="dialog" aria-labelledby="mcp-title" tabindex="-1" onkeydown={key} use:take>
  <header>
    <h3 id="mcp-title"><span class="kicker">MCP</span>{t('mcp.title')}</h3>
    <button class="close" onclick={() => (mcp.open = false)} aria-label={t('mcp.close')}><Icon name="close" size={18} stroke={2.2} /></button>
  </header>
  {#if st}
    <div class="top">
      <label class="switch">
        <input type="checkbox" checked={st.on} disabled={mcp.busy} onchange={(e) => void mcp.set(e.currentTarget.checked)} />
        {t('mcp.enable')}
      </label>
      <label class="port">{t('mcp.port')}
        <input type="number" min="1024" max="65535" value={st.port} disabled={mcp.busy} onchange={port} />
      </label>
    </div>
    {#if st.error}<p class="warn">{st.error}</p>{/if}
    {#if st.on}
      <span class="n">{t('mcp.address')}</span>
      {@render line(st.url)}
      <span class="n">{t('mcp.claude_code')}</span>
      {@render line(command)}
    {/if}
    <span class="n" id="mcp-access">{t('mcp.access')}</span>
    <div class="seg" role="radiogroup" aria-labelledby="mcp-access">
      {#each ACCESS as a (a)}
        <button role="radio" aria-checked={st.access === a} class:on={st.access === a} disabled={mcp.busy}
                onclick={() => void mcp.set(st.on, undefined, a)}>{t(`mcp.access_${a}` as MsgKey)}</button>
      {/each}
    </div>
    <p class="note">{t(`mcp.access_${st.access}_hint` as MsgKey)} {t('mcp.hint')}</p>

    <span class="n">{t('mcp.history')}</span>
    {#if mcp.log.length}
      <ul>
        {#each mcp.log as c (c.id)}
          <li>
            <span class="what" title={what(c)}>{what(c)}</span>
            <span class="when">{when(c.time)}{c.rollback_of ? ` · ${t('mcp.is_undo')}` : ''}{c.status !== 'done' ? ` · ${t('mcp.failed')}` : ''}</span>
            {#if c.rolled_back_by}
              <span class="done">{t('mcp.undone')}</span>
            {:else}
              <button class="ghost" disabled={mcp.busy || !studio.online} onclick={() => void mcp.undo(c.id)}>{t('mcp.undo')}</button>
            {/if}
          </li>
        {/each}
      </ul>
    {:else}
      <p class="note">{t('mcp.history_empty')}</p>
    {/if}
  {/if}
</div>

<style>
  /* a floating sheet over the page, above the status bar (as ReampPanel) */
  .panel {
    position: fixed; z-index: 55; right: 16px; bottom: 44px; width: min(620px, calc(100vw - 32px));
    max-height: calc(100vh - 110px); overflow-y: auto; padding: 18px 20px; border-radius: 16px;
    background: var(--deep); box-shadow: var(--float-shadow);
  }
  .panel:focus { outline: none; }
  header { display: flex; align-items: center; gap: 8px; margin-bottom: 14px; }
  h3 { display: flex; align-items: center; gap: 10px; margin: 0 auto 0 0; font: 600 22px/28px var(--f-display); color: var(--primary); }
  .kicker { padding: 3px 10px; border-radius: 12px; background: var(--accent-bg); color: var(--accent); font: 600 13px/16px var(--f-display); }
  .close { display: grid; place-items: center; width: 32px; height: 32px; border-radius: 16px; background: var(--raised); color: var(--second); }
  .close:hover { background: var(--picked); color: var(--primary); }
  .top { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
  .switch { display: flex; align-items: center; gap: 12px; font: 600 15px var(--f-display); color: var(--primary); cursor: pointer; }
  .switch input {
    -webkit-appearance: none; appearance: none; flex: none; position: relative; width: 36px; height: 22px; margin: 0;
    border-radius: 11px; background: var(--raised); cursor: pointer; transition: background 0.15s;
  }
  .switch input::after {
    content: ''; position: absolute; top: 3px; left: 3px; width: 16px; height: 16px; border-radius: 50%;
    background: var(--second); transition: transform 0.15s, background 0.15s;
  }
  .switch input:checked { background: var(--accent); }
  .switch input:checked::after { transform: translateX(14px); background: var(--on-fill); }
  .switch input:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .port { display: flex; align-items: center; gap: 10px; font: 500 14px var(--f-display); color: var(--second); }
  .port input {
    width: 84px; height: 32px; padding: 0 10px; border: 0; border-radius: 10px; background: var(--surface);
    font: 600 15px var(--f-display); color: var(--primary); appearance: textfield; -moz-appearance: textfield;
  }
  .port input::-webkit-inner-spin-button { display: none; }
  .port input:focus-visible { outline: 2px solid var(--accent); }
  .n { display: block; margin: 16px 0 6px; font: 500 14px var(--f-display); color: var(--second); }
  .line { display: flex; align-items: center; gap: 8px; padding: 6px 6px 6px 14px; border-radius: 12px; background: var(--surface); }
  code { flex: 1; min-width: 0; overflow-wrap: anywhere; font: 500 13px/1.4 ui-monospace, Consolas, monospace; color: var(--primary); user-select: text; }
  .ghost {
    display: flex; flex: none; align-items: center; gap: 6px; height: 28px; padding: 0 12px; border-radius: 14px;
    background: var(--raised); font: 600 14px var(--f-display); color: var(--primary); white-space: nowrap;
  }
  .ghost:hover:not(:disabled) { background: var(--picked); }
  .ghost:disabled { opacity: 0.45; cursor: default; }
  .seg { display: flex; width: fit-content; gap: 2px; height: 36px; padding: 3px; border-radius: 18px; background: var(--surface); }
  .seg button { padding: 0 14px; border-radius: 15px; font: 600 15px var(--f-display); color: var(--second); white-space: nowrap; }
  .seg button:hover:not(.on) { color: var(--primary); }
  .seg button.on { background: var(--raised); color: var(--primary); }
  .warn { margin: 12px 0 0; padding: 10px 14px; border-radius: 12px; background: var(--problem-bg); font: 500 14px/1.4 var(--f-display); color: var(--problem); }
  .note { margin: 8px 2px 0; font: 500 14px/1.45 var(--f-display); color: var(--quiet); }
  ul { max-height: 220px; margin: 0; padding: 0; overflow-y: auto; list-style: none; border-radius: 12px; background: var(--surface); }
  li { display: flex; align-items: center; gap: 12px; min-height: 40px; padding: 5px 6px 5px 14px; }
  .what { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font: 600 14px var(--f-display); color: var(--primary); }
  .when, .done { flex: none; font: 500 13px var(--f-display); color: var(--quiet); }
  .done { padding: 0 12px; }
</style>
