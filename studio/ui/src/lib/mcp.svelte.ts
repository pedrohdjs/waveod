// The MCP server (waveod_studio/mcp_server.py): Claude and other assistants of this computer using the Studio. Off
// until it is turned on here; the panel (McpPanel.svelte) shows its address, what it may do and what it saved, with
// the way back from each write.

import { errorText } from './api';
import { t } from './i18n.svelte';
import { studio } from './store.svelte';
import type { McpAccess, McpChange, McpState } from './types';

class Mcp {
  open = $state(false);
  st = $state<McpState | null>(null);
  log = $state<McpChange[]>([]);
  busy = $state(false);

  toggle() {
    this.open = !this.open;
    if (this.open) void this.read();
  }

  async read() {
    try {
      this.st = await studio.direct((b) => b.mcpState());
      this.log = await studio.direct((b) => b.mcpHistory());
    } catch (e) {
      studio.say(errorText(e), 'error');
    }
  }

  async set(on: boolean, port?: number, access?: McpAccess) {
    this.busy = true;
    try {
      this.st = await studio.direct((b) => b.mcpSet(on, port, access));
    } catch (e) {
      studio.say(errorText(e), 'error');
      await this.read();
    } finally {
      this.busy = false;
    }
  }

  /** one write undone; what would be lost is asked about first */
  async undo(id: string) {
    if (this.busy) return;
    this.busy = true;
    try {
      let force = false, discard = false;
      for (;;) {
        const r = await studio.call((b) => b.mcpRollback(id, force, discard));
        if (r.done) {
          studio.say(t('mcp.undone_toast'));
          break;
        }
        const conflict = r.ask === 'conflict';
        const go = await studio.ask({
          title: t(conflict ? 'mcp.conflict_title' : 'mcp.unsaved_title'),
          text: t(conflict ? 'mcp.conflict_text' : 'mcp.unsaved_text'),
          actions: [{ id: 'go', label: t('mcp.undo'), kind: 'danger' }, { id: 'no', label: t('mcp.keep') }],
        });
        if (go !== 'go') break;
        if (conflict) force = true;
        else discard = true;
      }
    } catch (e) {
      studio.say(errorText(e), 'error');
    } finally {
      this.busy = false;
      await this.read();
    }
  }
}

export const mcp = new Mcp();
