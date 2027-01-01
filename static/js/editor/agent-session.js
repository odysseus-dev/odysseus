/**
 * Agent session of the image editor: the scoped agent behind Quick Edit and the
 * command bridge that lets in-app agents drive the open editor. The session id
 * is read once, when the editor is built.
 */
import { startEditorBridge as _startEditorBridge } from './editor-bridge.js';
import { state } from './state.js';
import { createEditorAgent as _createEditorAgent } from './editor-agent.js';

export function startAgentSession({
  _getSelectedQuickEditModel,
  _getSelectedQuickEditAgentModel,
}) {
  // Subscribe to the agent command bridge so in-app agents can drive this open
  // editor (GET bridge/events -> run op -> POST bridge/result).
  if (typeof window !== 'undefined') {
    try { window.__geEditorBridge && window.__geEditorBridge.stop(); } catch (_) {}
    const agentBridgeSession = window.geEditorBridgeSession || String(state.editorSessionToken || 'default');
    try {
      // Scoped photo_editor agent path: the Quick Edit popup posts
      // {prompt,session,state,screenshot} to the HARNESS endpoint; its
      // run_editor_command / ai_edit_image / generate_image tools execute here
      // through the bridge below, streaming each step back into the popup.
      window.geEditorAgent = _createEditorAgent({
        control: window.geEditorControl,
        endpoint: window.geEditorAgentEndpoint || '/api/editor/agent',
        getSession: () => agentBridgeSession,
        getModel: () => _getSelectedQuickEditModel(),
        getGenerationModel: () => {
          const value = document.getElementById('ge-ai-model')?.value || '';
          return value.includes('::') ? value.slice(value.indexOf('::') + 2) : '';
        },
        getAgentModel: () => _getSelectedQuickEditAgentModel(),
      });
    } catch (e) { console.error('[ge-editor] agent init failed', e); }
    try {
      window.__geEditorBridge = _startEditorBridge({
        control: window.geEditorControl,
        session: agentBridgeSession,
        onCommand: (payload, cmd) => {
          try { window.geEditorAgent && window.geEditorAgent.reportStep(payload, cmd); } catch (_) {}
        },
      });
    } catch (e) { console.error('[ge-editor] bridge init failed', e); }
  }
}
