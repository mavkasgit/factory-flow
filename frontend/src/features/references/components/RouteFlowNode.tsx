import { memo } from "react";
import { Handle, Position } from "@xyflow/react";
import type { Node, NodeProps } from "@xyflow/react";
import { Badge } from "@/shared/ui/badge";
import { renderIcon } from "@/shared/ui/EntityDialog";
import { CheckCircle, GitBranch } from "lucide-react";
import type { SectionType } from "@/shared/api/sections";

export interface RouteFlowNodeData extends Record<string, unknown> {
  section_id: number;
  section_code: string;
  section_name: string;
  icon: string | null;
  icon_color: string | null;
  section_type?: SectionType | null;
  operation_code: string | null;
  operation_name: string;
  norm_time_minutes: number | null;
  is_final: boolean;
  allow_parallel: boolean;
  requires_acceptance: boolean;
  usedInRoutes?: number;
  readOnly?: boolean;
  occupiedPorts?: {
    right?: boolean;
    left?: boolean;
  };
  isStartNode?: boolean;
  isEndNode?: boolean;
  onInsertAtStart?: () => void;
  onInsertAtEnd?: () => void;
}

function RouteFlowNodeComponent({ data, selected }: NodeProps<Node<RouteFlowNodeData>>) {
  const nodeData = data as RouteFlowNodeData;
  const occupied = nodeData.occupiedPorts || {};
  const readOnly = nodeData.readOnly || false;
  const accentColor = nodeData.icon_color || "#6B7280";

  const getPortStyle = (port: 'right' | 'left') => {
    const isOccupied = Boolean(occupied[port]);

    return {
      width: 16,
      height: 16,
      background: isOccupied ? '#6b7280' : '#3b82f6',
      border: '3px solid white',
      boxShadow: isOccupied ? '0 0 0 2px rgba(107, 114, 128, 0.5)' : '0 0 0 1px rgba(59, 130, 246, 0.3)',
      transition: 'all 0.15s ease',
      cursor: readOnly ? 'default' : isOccupied ? 'not-allowed' : 'crosshair',
      opacity: readOnly ? 0 : isOccupied ? 0.6 : 1,
      pointerEvents: (readOnly ? 'none' : 'all') as any,
      zIndex: 10,
    };
  };

  const getPortTitle = (port: 'right' | 'left') => {
    const isOccupied = Boolean(occupied[port]);
    return isOccupied ? `Порт ${port} занят` : `Порт ${port} свободен`;
  };

  return (
    <div
      data-testid="route-flow-node"
      data-section-code={nodeData.section_code}
      data-section-id={nodeData.section_id}
      className={`
        relative w-[300px] rounded-lg border-2 bg-card p-3 shadow-xs transition-all
        ${selected ? "border-primary ring-2 ring-primary/20" : "border-border"}
        ${nodeData.is_final ? "border-green-500 bg-green-50/50" : ""}
      `}
    >
      <Handle
        type="source"
        position={Position.Right}
        style={getPortStyle('right')}
        className="hover:!w-5 hover:!h-5 hover:!bg-blue-600 hover:shadow-lg active:scale-90"
        id="right"
        title={getPortTitle('right')}
      />

      <div className="flex items-start gap-2 mb-2">
        {nodeData.icon && (
          <div
            className="flex h-10 w-10 shrink-0 items-center justify-center rounded-md"
            style={{ backgroundColor: `${accentColor}20` }}
          >
            <span style={{ color: accentColor }}>
              {renderIcon(nodeData.icon, "h-5 w-5")}
            </span>
          </div>
        )}
        <div className="flex-1 min-w-0">
          <div className="text-sm font-semibold leading-tight break-words">
            {nodeData.section_name}
          </div>
        </div>
      </div>

      {nodeData.operation_name && (
        <div className="mb-2 rounded-sm bg-muted px-2 py-1 text-xs">
          {nodeData.operation_name}
        </div>
      )}

      {nodeData.norm_time_minutes && (
        <div className="text-xs text-muted-foreground mb-2">
          ⏱ {nodeData.norm_time_minutes} мин
        </div>
      )}

      <div className="flex flex-wrap gap-1">
        {nodeData.is_final && (
          <Badge variant="outline" className="bg-green-50 text-green-700 border-green-200 text-[10px]">
            <CheckCircle className="h-3 w-3 mr-1" />
            Финал
          </Badge>
        )}
        {nodeData.allow_parallel && (
          <Badge variant="outline" className="bg-blue-50 text-blue-700 border-blue-200 text-[10px]">
            <GitBranch className="h-3 w-3 mr-1" />
            Параллельно
          </Badge>
        )}
      </div>

      <Handle
        type="target"
        position={Position.Left}
        style={getPortStyle('left')}
        className="hover:!w-5 hover:!h-5 hover:!bg-blue-600 hover:shadow-lg active:scale-90"
        id="left"
        title={getPortTitle('left')}
      />

      {!readOnly && nodeData.isStartNode && (
        <button
          type="button"
          data-testid="route-insert-start"
          onClick={(e) => {
            e.stopPropagation();
            nodeData.onInsertAtStart?.();
          }}
          className="absolute left-[-22px] top-1/2 -translate-y-1/2 h-6 w-6 rounded-full border bg-background text-muted-foreground hover:text-foreground hover:border-primary shadow-xs text-sm leading-none z-20 cursor-pointer"
          title="Добавить в начало"
        >
          +
        </button>
      )}
      {!readOnly && nodeData.isEndNode && (
        <button
          type="button"
          data-testid="route-insert-end"
          onClick={(e) => {
            e.stopPropagation();
            nodeData.onInsertAtEnd?.();
          }}
          className="absolute right-[-22px] top-1/2 -translate-y-1/2 h-6 w-6 rounded-full border bg-background text-muted-foreground hover:text-foreground hover:border-primary shadow-xs text-sm leading-none z-20 cursor-pointer"
          title="Добавить в конец"
        >
          +
        </button>
      )}
    </div>
  );
}

export const RouteFlowNode = memo(RouteFlowNodeComponent);
RouteFlowNode.displayName = "RouteFlowNode";