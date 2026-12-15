import { OrchestratorChat } from '../components/OrchestratorChat';
import { SystemPanel } from '../components/Chat/SystemPanel';
import { useAppStore } from '../lib/store';

export function ChatPage() {
  const systemPanelOpen = useAppStore((s) => s.systemPanelOpen);

  return (
    <div className="flex h-full overflow-hidden">
      <div className="flex-1 min-w-0">
        <OrchestratorChat />
      </div>
      {systemPanelOpen && <SystemPanel />}
    </div>
  );
}
