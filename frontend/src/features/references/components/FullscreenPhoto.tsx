import React, { useEffect, useRef, useState } from "react";
import { Plus, Minus, X, Maximize2, Download, Copy, Check, ExternalLink } from "lucide-react";
import { useFullscreenElement } from "@/shared/lib/useFullscreenElement";
import { copyPhoto, downloadPhoto } from "../lib/photoTransfer";

export function FullscreenPhoto({
  src,
  alt,
  onClose,
}: {
  src: string;
  alt: string;
  onClose: () => void;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const imageRef = useRef<HTMLImageElement>(null);
  const [scale, setScale] = useState(1);
  const [translate, setTranslate] = useState({ x: 0, y: 0 });
  const isDragging = useRef(false);
  const dragStart = useRef({ x: 0, y: 0 });
  const translateStart = useRef({ x: 0, y: 0 });
  const clickStart = useRef({ x: 0, y: 0 });
  const hasDragged = useRef(false);
  const [notice, setNotice] = useState<{ text: string; tone: "success" | "error" | "info" } | null>(null);
  const [copied, setCopied] = useState(false);
  const noticeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const copiedTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    if (noticeTimer.current) clearTimeout(noticeTimer.current);
    if (copiedTimer.current) clearTimeout(copiedTimer.current);
  }, []);

  const showNotice = (text: string, tone: "success" | "error" | "info") => {
    setNotice({ text, tone });
    if (noticeTimer.current) clearTimeout(noticeTimer.current);
    noticeTimer.current = setTimeout(() => setNotice(null), 4000);
  };

  const handleCopy = async () => {
    // По HTTP браузер не даёт странице положить картинку в буфер: без secure
    // context есть только нативное меню. Говорим об этом, а не рисуем ложное
    // «скопировано» (execCommand кладёт HTML/текст, а не пиксели).
    // Проверка доступности Clipboard API, а не само копирование.
    const canWriteClipboard = typeof navigator.clipboard?.write === "function"; // reactuse-ok: проверка доступности, не копирование
    if (!canWriteClipboard) {
      showNotice("По HTTP — правый клик по фото → «Копировать изображение»", "info");
      return;
    }
    try {
      await copyPhoto(src, imageRef.current);
      setCopied(true);
      showNotice("Фото скопировано в буфер обмена", "success");
      if (copiedTimer.current) clearTimeout(copiedTimer.current);
      copiedTimer.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      showNotice("Не удалось скопировать — скачайте файл", "error");
    }
  };

  const handleDownload = async () => {
    try {
      const fileName = await downloadPhoto(src);
      showNotice(`Файл ${fileName} сохранён`, "success");
    } catch {
      showNotice("Не удалось скачать фото", "error");
    }
  };

  const { enter, exit } = useFullscreenElement(containerRef, {
    onExit: onClose,
    // Отказ в полном экране не должен ломать оверлей: в киоске браузер может
    // не дать жест, но фото всё равно открыто и закрывается по Esc.
    onError: () => {},
  });

  useEffect(() => {
    // Вход без жеста: браузер вправе отказать, тогда onError промолчит.
    void enter().catch(() => {});

    // Esc закрывает оверлей и без Fullscreen API: в киоске браузер может
    // отказать в requestFullscreen, а выход из полноэкранного режима сам по
    // себе приходит сюда же — через onExit хука (событие fullscreenchange).
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
      void exit().catch(() => {});
    };
  }, [enter, exit, onClose]);

  const zoomToPoint = (clientX: number, clientY: number, newScale: number) => {
    const container = containerRef.current;
    if (!container) return;
    const rect = container.getBoundingClientRect();
    const px = clientX - rect.left - rect.width / 2;
    const py = clientY - rect.top - rect.height / 2;

    setTranslate((prev) => ({
      x: px - (px - prev.x) * (newScale / scale),
      y: py - (py - prev.y) * (newScale / scale),
    }));
    setScale(newScale);
  };

  const handleWheel = (e: React.WheelEvent) => {
    e.preventDefault();
    const delta = e.deltaY > 0 ? -0.15 : 0.15;
    const newScale = Math.max(0.5, Math.min(10, scale + delta));
    if (newScale !== scale) {
      zoomToPoint(e.clientX, e.clientY, newScale);
    }
  };

  const handleMouseDown = (e: React.MouseEvent) => {
    if (e.button !== 0) return;
    isDragging.current = true;
    hasDragged.current = false;
    dragStart.current = { x: e.clientX, y: e.clientY };
    translateStart.current = { ...translate };
    clickStart.current = { x: e.clientX, y: e.clientY };
  };

  const handleMouseMove = (e: React.MouseEvent) => {
    if (!isDragging.current) return;
    const dx = e.clientX - dragStart.current.x;
    const dy = e.clientY - dragStart.current.y;
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) {
      hasDragged.current = true;
    }
    setTranslate({
      x: translateStart.current.x + dx,
      y: translateStart.current.y + dy,
    });
  };

  const handleMouseUp = (e: React.MouseEvent) => {
    if (!isDragging.current) return;
    isDragging.current = false;

    if (!hasDragged.current) {
      const dist = Math.hypot(e.clientX - clickStart.current.x, e.clientY - clickStart.current.y);
      if (dist < 5) {
        const newScale = scale >= 3 ? 1 : Math.min(10, scale * 1.6);
        zoomToPoint(e.clientX, e.clientY, newScale);
      }
    }
  };

  const handleDoubleClick = () => {
    setScale(1);
    setTranslate({ x: 0, y: 0 });
  };

  return (
    <div
      ref={containerRef}
      className="fixed inset-0 z-[100] bg-black flex items-center justify-center overflow-hidden select-none"
      onWheel={handleWheel}
      onMouseDown={handleMouseDown}
      onMouseMove={handleMouseMove}
      onMouseUp={handleMouseUp}
      onMouseLeave={handleMouseUp}
      onDoubleClick={handleDoubleClick}
    >
      <div
        className="absolute top-4 right-4 flex gap-2 z-10"
        onMouseDown={(e) => e.stopPropagation()}
        onDoubleClick={(e) => e.stopPropagation()}
      >
        <button
          onClick={() => void handleCopy()}
          className="p-2.5 bg-zinc-900/90 hover:bg-zinc-800 text-zinc-200 hover:text-white rounded-full border border-zinc-700/60 shadow-lg backdrop-blur-xs transition-all active:scale-95 duration-150"
          type="button"
          title="Копировать фото"
          aria-label="Копировать фото"
        >
          {copied ? <Check className="w-5 h-5 text-green-400" /> : <Copy className="w-5 h-5" />}
        </button>
        <button
          onClick={() => void handleDownload()}
          className="p-2.5 bg-zinc-900/90 hover:bg-zinc-800 text-zinc-200 hover:text-white rounded-full border border-zinc-700/60 shadow-lg backdrop-blur-xs transition-all active:scale-95 duration-150"
          type="button"
          title="Скачать фото"
          aria-label="Скачать фото"
        >
          <Download className="w-5 h-5" />
        </button>
        <button
          onClick={() => window.open(src, "_blank", "noopener,noreferrer")}
          className="p-2.5 bg-zinc-900/90 hover:bg-zinc-800 text-zinc-200 hover:text-white rounded-full border border-zinc-700/60 shadow-lg backdrop-blur-xs transition-all active:scale-95 duration-150"
          type="button"
          title="Открыть в новой вкладке"
          aria-label="Открыть в новой вкладке"
        >
          <ExternalLink className="w-5 h-5" />
        </button>
        <button
          onClick={() => {
            const newScale = Math.min(10, scale * 1.5);
            const rect = containerRef.current?.getBoundingClientRect();
            if (rect) zoomToPoint(rect.left + rect.width / 2, rect.top + rect.height / 2, newScale);
          }}
          className="p-2.5 bg-zinc-900/90 hover:bg-zinc-800 text-zinc-200 hover:text-white rounded-full border border-zinc-700/60 shadow-lg backdrop-blur-xs transition-all active:scale-95 duration-150"
          type="button"
          title="Приблизить (+)"
        >
          <Plus className="w-5 h-5" />
        </button>
        <button
          onClick={() => {
            const newScale = Math.max(0.5, scale / 1.5);
            const rect = containerRef.current?.getBoundingClientRect();
            if (rect) zoomToPoint(rect.left + rect.width / 2, rect.top + rect.height / 2, newScale);
          }}
          className="p-2.5 bg-zinc-900/90 hover:bg-zinc-800 text-zinc-200 hover:text-white rounded-full border border-zinc-700/60 shadow-lg backdrop-blur-xs transition-all active:scale-95 duration-150"
          type="button"
          title="Отдалить (-)"
        >
          <Minus className="w-5 h-5" />
        </button>
        <button
          onClick={handleDoubleClick}
          className="p-2.5 bg-zinc-900/90 hover:bg-zinc-800 text-zinc-200 hover:text-white rounded-full border border-zinc-700/60 shadow-lg backdrop-blur-xs transition-all active:scale-95 duration-150"
          type="button"
          title="Сбросить масштаб"
        >
          <Maximize2 className="w-5 h-5" />
        </button>
        <button
          onClick={(e) => {
            e.stopPropagation();
            // exit() закроет свой fullscreen; если его не было — оверлей всё
            // равно закрывается, чтобы кнопка не оказалась мёртвой.
            void exit().catch(() => {});
            onClose();
          }}
          className="p-2.5 bg-zinc-900/90 hover:bg-zinc-800 text-zinc-200 hover:text-white rounded-full border border-zinc-700/60 shadow-lg backdrop-blur-xs transition-all active:scale-95 duration-150"
          type="button"
          title="Закрыть"
        >
          <X className="w-5 h-5" />
        </button>
      </div>

      {notice && (
        <div
          role="status"
          className={`absolute bottom-16 left-1/2 -translate-x-1/2 z-10 rounded-full px-4 py-2 text-sm text-white shadow-lg backdrop-blur-xs ${
            notice.tone === "error"
              ? "bg-red-600/90"
              : notice.tone === "info"
                ? "bg-zinc-700/90"
                : "bg-green-600/90"
          }`}
        >
          {notice.text}
        </div>
      )}

      <div className="absolute bottom-4 left-4 text-white/60 text-sm z-10 pointer-events-none">
        {Math.round(scale * 100)}% • ЛКМ: приблизить/перетащить • Колесико: зум • Двойной клик: сброс • ПКМ: меню браузера
      </div>

      <img
        ref={imageRef}
        src={src}
        alt={alt}
        draggable={false}
        className="max-h-full max-w-full object-contain transition-transform duration-75 ease-out"
        style={{
          transform: `translate(${translate.x}px, ${translate.y}px) scale(${scale})`,
          cursor: isDragging.current ? "grabbing" : scale > 1 ? "grab" : "zoom-in",
        }}
      />
    </div>
  );
}
