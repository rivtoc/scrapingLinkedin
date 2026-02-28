/**
 * POST /api/contacts/scrape
 * Body : { "linkedin_url": "https://linkedin.com/in/..." }
 *
 * 1. Appelle le service Python pour scraper le profil
 * 2. Insère le contact dans la table Supabase `contacts`
 * 3. Retourne le contact créé
 *
 * Env vars nécessaires (dans .env.local) :
 *   SCRAPER_URL        = https://votre-service.railway.app   (ou http://localhost:8000 en dev)
 *   SCRAPER_API_KEY    = la valeur de API_KEY côté Python
 *   NEXT_PUBLIC_SUPABASE_URL
 *   SUPABASE_SERVICE_ROLE_KEY   ← clé service (pas la anon key) pour écrire côté serveur
 */

import { createClient } from "@supabase/supabase-js";
import { NextRequest, NextResponse } from "next/server";

// Client Supabase avec la clé service (server-side uniquement)
const supabase = createClient(
  process.env.NEXT_PUBLIC_SUPABASE_URL!,
  process.env.SUPABASE_SERVICE_ROLE_KEY!
);

export async function POST(req: NextRequest) {
  // ── 1. Validation de l'input ──────────────────────────────────────────────
  const body = await req.json().catch(() => null);
  const linkedin_url: string = body?.linkedin_url?.trim() ?? "";

  if (!linkedin_url || !linkedin_url.includes("linkedin.com/in/")) {
    return NextResponse.json(
      { error: "URL de profil LinkedIn invalide." },
      { status: 400 }
    );
  }

  // ── 2. Appel au service Python ────────────────────────────────────────────
  let scraped: Record<string, string | null>;

  try {
    const scraperRes = await fetch(
      `${process.env.SCRAPER_URL}/scrape`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "x-api-key": process.env.SCRAPER_API_KEY ?? "",
        },
        body: JSON.stringify({ url: linkedin_url }),
        signal: AbortSignal.timeout(60_000), // 60 s max
      }
    );

    if (!scraperRes.ok) {
      const msg = await scraperRes.text();
      return NextResponse.json(
        { error: `Le service de scraping a répondu avec une erreur : ${msg}` },
        { status: 502 }
      );
    }

    const scraperJson = await scraperRes.json();

    if (!scraperJson.success) {
      return NextResponse.json(
        { error: scraperJson.error ?? "Erreur inconnue du scraper." },
        { status: 422 }
      );
    }

    scraped = scraperJson.data;
  } catch (err: unknown) {
    const message = err instanceof Error ? err.message : String(err);
    return NextResponse.json(
      { error: `Impossible de joindre le service de scraping : ${message}` },
      { status: 503 }
    );
  }

  // ── 3. Insertion dans Supabase ────────────────────────────────────────────
  const { data: contact, error: dbError } = await supabase
    .from("contacts")
    .insert({
      full_name: scraped.full_name ?? "Inconnu",
      company: scraped.company,
      job_title: scraped.job_title,
      email: scraped.email,
      linkedin_url: scraped.linkedin_url,
      notes: scraped.notes,
    })
    .select()
    .single();

  if (dbError) {
    console.error("[scrape] Supabase insert error:", dbError);
    return NextResponse.json(
      { error: `Erreur lors de la sauvegarde : ${dbError.message}` },
      { status: 500 }
    );
  }

  return NextResponse.json({ success: true, contact }, { status: 201 });
}
