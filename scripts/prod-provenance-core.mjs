// Ядро provenance прода: ревизия образа и сравнение с HEAD.
//
// Зачем: ответ «на каком коммите собран прод» раньше собирался по датам
// образов и содержимому контейнеров. OCI-метка превращает его в одну команду
// (`npm run prod:status`) и ловит отставание сразу (#retro 2026-12-02).
//
// Метку ставит `scripts/prod-up.mjs` через `build.args` compose; значение —
// короткий SHA, у сборки из грязного дерева — суффикс `-dirty`.

export const REVISION_LABEL = "org.opencontainers.image.revision";
export const UNKNOWN_REVISION = "unknown";

/**
 * Что реально уходит в образ и его запуск. Грязь вне этих путей (например,
 * `scripts/` соседнего агента) сборку не портит и метку `-dirty` не заслуживает.
 */
export const BUILD_INPUT_PATHS = [
  "backend",
  "frontend",
  "infra/compose/docker-compose.prod.yml",
];

/** Ревизия, которую получит образ: `abc1234` или `abc1234-dirty`. */
export function revisionFromHead(sha, dirty) {
  return dirty ? `${sha}-dirty` : sha;
}

/**
 * Состояние метки против HEAD.
 * - `match` — тот же коммит;
 * - `match-dirty` — тот же коммит, но образ собран из грязного дерева;
 * - `missing` — образа/контейнера нет (`actual === null`);
 * - `unlabeled` — метки нет (образ старой сборки);
 * - `drift` — другой коммит.
 */
export function classifyRevision(actual, headSha) {
  if (actual === null) return "missing";
  if (!actual || actual === UNKNOWN_REVISION) return "unlabeled";
  if (actual === headSha) return "match";
  if (actual === `${headSha}-dirty`) return "match-dirty";
  return "drift";
}

function stateNote(state, surface, distance) {
  if (state === "match") return "";
  if (state === "match-dirty") return "← собрано из грязного дерева";
  if (state === "missing") return "← не найден";
  if (state === "unlabeled") return "← метки нет (образ старой сборки)";
  const surfaceText = surface === "container" ? "контейнер" : "образ";
  return distance
    ? `← ${surfaceText} ${distance}`
    : `← ${surfaceText} не совпадает с HEAD`;
}

/**
 * Текстовый отчёт для `prod:status`.
 *
 * `services` — [{ name, imageRevision, containerRevision, distance }];
 * `distance` — готовая фраза про расхождение («отстаёт на 1 коммит»), её
 * считает вызывающий код по git. `ok` — все поверхности на HEAD.
 */
export function formatStatusReport({ head, dirty, services }) {
  const lines = [`HEAD: ${head}${dirty ? " (входы сборки грязные)" : ""}`];
  let ok = true;

  for (const service of services) {
    const surfaces = [
      ["образ", "image", service.imageRevision],
      ["контейнер", "container", service.containerRevision],
    ];
    for (const [title, surface, actual] of surfaces) {
      const state = classifyRevision(actual, head);
      if (state !== "match") ok = false;
      const shown = actual || "—";
      const note = stateNote(state, surface, service.distance);
      lines.push(`${service.name.padEnd(8)} ${title.padEnd(9)} ${shown}${note ? `  ${note}` : ""}`);
    }
  }

  lines.push(ok ? "итог: прод собран с HEAD" : "итог: прод НЕ совпадает с HEAD");
  return { ok, text: lines.join("\n") };
}
