"use client";

/**
 * Formulaire minimaliste : l'utilisateur colle une URL LinkedIn,
 * le serveur scrape + insère dans la table contacts.
 *
 * À placer dans vos pages/composants selon votre arborescence Next.js.
 */

import { useState } from "react";

interface Contact {
  id: string;
  full_name: string;
  company: string | null;
  job_title: string | null;
  email: string | null;
  linkedin_url: string;
  notes: string | null;
}

export default function LinkedInScrapeForm() {
  const [url, setUrl] = useState("");
  const [status, setStatus] = useState<"idle" | "loading" | "ok" | "error">("idle");
  const [contact, setContact] = useState<Contact | null>(null);
  const [errorMsg, setErrorMsg] = useState("");

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setStatus("loading");
    setContact(null);
    setErrorMsg("");

    try {
      const res = await fetch("/api/contacts/scrape", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ linkedin_url: url }),
      });

      const json = await res.json();

      if (!res.ok || !json.success) {
        setErrorMsg(json.error ?? "Une erreur est survenue.");
        setStatus("error");
        return;
      }

      setContact(json.contact);
      setStatus("ok");
      setUrl("");
    } catch {
      setErrorMsg("Impossible de contacter le serveur.");
      setStatus("error");
    }
  }

  return (
    <div>
      <form onSubmit={handleSubmit} style={{ display: "flex", gap: 8 }}>
        <input
          type="url"
          placeholder="https://www.linkedin.com/in/..."
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          required
          style={{ flex: 1, padding: "8px 12px", borderRadius: 6, border: "1px solid #ccc" }}
        />
        <button
          type="submit"
          disabled={status === "loading"}
          style={{ padding: "8px 16px", borderRadius: 6, cursor: "pointer" }}
        >
          {status === "loading" ? "Scraping…" : "Importer"}
        </button>
      </form>

      {status === "error" && (
        <p style={{ color: "red", marginTop: 8 }}>{errorMsg}</p>
      )}

      {status === "ok" && contact && (
        <div style={{ marginTop: 12, padding: 12, background: "#f0fdf4", borderRadius: 8 }}>
          <strong>Contact ajouté ✓</strong>
          <p>{contact.full_name} — {contact.job_title ?? "?"} @ {contact.company ?? "?"}</p>
          {contact.email && <p>Email : {contact.email}</p>}
        </div>
      )}
    </div>
  );
}
