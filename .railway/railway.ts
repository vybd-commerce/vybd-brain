// Railway infrastructure for the brain (docs/DEPLOY.md).
// Project `vybd` is shared with other repos: this file owns only the partial "brain"
// (service `brain` and its database `brain-db`). From the repo root:
//   (cd .railway && npm install) && railway link -p vybd -e production
//   railway config plan && railway config apply
// Secret values are never in this file: `preserve()` keeps what is set in Railway.
import { defineRailway, github, postgres, preserve, project, service } from "railway/iac";

export const partial = "brain";

export default defineRailway(() => {
  // Railway's Postgres image ships pgvector; the brain migration runs CREATE EXTENSION vector.
  const db = postgres("brain-db");
  const e = db.env;

  const brain = service("brain", {
    source: github("vybd-commerce/vybd-brain", { branch: "main" }),
    build: { builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    healthcheck: "/healthz",
    healthcheckTimeout: 180,
    env: {
      // SQLAlchemy needs the psycopg driver in the scheme, so the URL is built from parts.
      DATABASE_URL: `postgresql+psycopg://${e.PGUSER}:${e.PGPASSWORD}@${e.PGHOST}:${e.PGPORT}/${e.PGDATABASE}`,
      LLM_PROVIDER: "openai_compat",
      LLM_BASE_URL: "https://openrouter.ai/api/v1",
      LLM_API_KEY: preserve(),
      LLM_MODEL: preserve(),
      LLM_MODELS: preserve(),
      EMBED_PROVIDER: "openai_compat",
      EMBED_BASE_URL: "https://openrouter.ai/api/v1",
      EMBED_MODEL: preserve(),
      // Baked into the first migration: changing it later means a new vector column.
      EMBED_DIM: "1024",
      ALLOW_PAID_MODELS: preserve(),
      SEARCH_PROVIDER: "fake",
      PUBLIC_SIGNUP: "false",
      // The bots service sends team events signed with this (vybd-commerce/bots).
      TEAM_BRAIN_SECRET: { generator: "${{secret(48)}}", isSealed: false },
    },
  });

  return project("vybd", { resources: [db, brain] });
});
