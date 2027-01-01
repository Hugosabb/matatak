// Site ouvert dans une appli (Instagram, Facebook, TikTok…) au lieu du navigateur (01/01/2027) : on propose d'en
// sortir. La partie marche dans l'appli (client/moteurSecours.ts), mais la progression y reste enfermée, l'appli
// MATATAK ne s'y installe pas, Google y refuse la connexion, et un geste suffit pour tout fermer.
//
// Android : un lien intent:// ouvre le navigateur par défaut. iPhone : Instagram bloque les liens vers Safari, seul
// son menu ••• en sort ; on explique le geste, avec le lien à copier.

import { lire } from './aventure/progression';

const CLE_FERME = 'mt-bandeau-appli-ferme';

const APPLIS: [RegExp, string][] = [
    [/Instagram/, 'Instagram'],
    [/Barcelona/, 'Threads'],
    [/MessengerForiOS|MessengerLite|Orca-Android|FB_IAB\/MESSENGER/, 'Messenger'],
    [/FBAN|FBAV|FB_IAB/, 'Facebook'],
    [/musical_ly|BytedanceWebview|TikTok|trill_/, 'TikTok'],
    [/Snapchat/, 'Snapchat'],
    [/LinkedInApp/, 'LinkedIn'],
    [/Pinterest/, 'Pinterest'],
    [/Twitter/, 'X'],
];

/** Nom de l'appli dans laquelle la page est ouverte (« cette appli » si on ne la reconnaît pas), ou null dans un
 *  vrai navigateur et dans l'appli MATATAK installée. */
export function appliHote(ua = navigator.userAgent, installee = (navigator as { standalone?: boolean }).standalone === true): string | null {
    if (installee) return null; // sur iPhone, l'appli installée s'annonce comme une page intégrée
    for (const [motif, nom] of APPLIS) if (motif.test(ua)) return nom;
    if (/Android/.test(ua) && /; wv\)/.test(ua)) return 'cette appli';
    if (/iPhone|iPad|iPod/.test(ua) && !/Safari\//.test(ua)) return 'cette appli';
    return null;
}

/** L'adresse à rouvrir ailleurs, sans les paramètres de suivi ajoutés par les réseaux. */
export function adressePropre(href: string): string {
    const url = new URL(href);
    for (const cle of [...url.searchParams.keys()]) {
        if (/^(utm_.*|fbclid|igsh|igshid|ttclid)$/.test(cle)) url.searchParams.delete(cle);
    }
    url.hash = '';
    return url.href;
}

/** Android : lien qui ouvre l'adresse dans le navigateur par défaut du téléphone. */
export function lienAndroid(adresse: string): string {
    const url = new URL(adresse);
    return `intent://${url.host}${url.pathname}${url.search}#Intent;scheme=${url.protocol.slice(0, -1)};`
        + 'action=android.intent.action.VIEW;category=android.intent.category.BROWSABLE;end';
}

const surAndroid = () => /Android/.test(navigator.userAgent);
const nomNavigateur = () => surAndroid() ? 'votre navigateur' : 'Safari';

function el<K extends keyof HTMLElementTagNameMap>(tag: K, cls: string, texte?: string): HTMLElementTagNameMap[K] {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (texte !== undefined) e.textContent = texte;
    return e;
}

/** Le presse-papiers est parfois refusé dans une appli : l'ancienne méthode prend le relais. */
async function copier(texte: string, dans: HTMLElement): Promise<boolean> {
    try {
        await navigator.clipboard.writeText(texte);
        return true;
    } catch {
        const champ = el('textarea', '');
        champ.value = texte;
        champ.readOnly = true;
        champ.style.cssText = 'position:fixed;opacity:0;font-size:16px';
        dans.appendChild(champ); // dans la fenêtre : le reste de la page ne peut pas prendre le curseur
        champ.select();
        champ.setSelectionRange(0, texte.length);
        let ok = false;
        try { ok = document.execCommand('copy'); } catch { /* refusé aussi */ }
        champ.remove();
        return ok;
    }
}

/** La fenêtre qui explique comment sortir de l'appli. */
export function ouvrirAideNavigateur() {
    const appli = appliHote() ?? 'cette appli';
    const adresse = adressePropre(window.location.href);
    document.getElementById('aide-navigateur')?.remove();
    const d = el('dialog', 'inst-dialog');
    d.id = 'aide-navigateur';
    d.setAttribute('aria-labelledby', 'aide-navigateur-titre');

    const fermer = el('button', 'inst-fermer', '×');
    fermer.type = 'button';
    fermer.setAttribute('aria-label', 'Fermer');
    fermer.onclick = () => d.close();

    const titre = el('h2', 'inst-titre', `Ouvrir dans ${nomNavigateur()}`);
    titre.id = 'aide-navigateur-titre';
    const etapes = el('ol', 'inst-etapes');
    [
        'Touchez ••• (ou ⋮) en haut à droite de l\'écran.',
        'Choisissez « Ouvrir dans le navigateur » (le nom change selon les téléphones).',
    ].forEach(t => etapes.appendChild(el('li', '', t)));

    const copie = el('button', 'mt-btn mt-btn-or mt-btn-large', 'Copier le lien');
    copie.type = 'button';
    const note = el('p', 'inst-note', `Puis collez-le dans ${nomNavigateur()}.`);
    copie.onclick = async () => {
        const ok = await copier(adresse, d);
        copie.textContent = ok ? 'Lien copié' : 'Copier le lien';
        if (!ok) note.textContent = `Tapez cette adresse dans ${nomNavigateur()} : ${adresse}`;
    };

    d.append(
        fermer, titre,
        el('p', 'inst-intro', `MATATAK est ouvert dans ${appli}. Dans ${nomNavigateur()}, vous gardez votre progression et vous pouvez installer l'appli.`),
        etapes,
        el('h3', 'inst-sous-titre', 'Vous ne trouvez pas ?'),
        copie, note,
    );
    d.addEventListener('click', e => { if (e.target === d) d.close(); });
    d.addEventListener('close', () => d.remove());
    document.body.appendChild(d);
    d.showModal();
}

/** Bandeau en haut de /jouer et de /connexion, seulement dans une appli. */
export function proposerLeNavigateur(vue: string) {
    const appli = appliHote();
    if (!appli) return;
    let texte: string;
    if (vue === 'jouer') {
        // Aventure déjà commencée ici : changer de navigateur la ferait repartir de zéro
        if ((lire()?.parties ?? 0) > 0) return;
        texte = `Vous êtes dans ${appli}. Pour garder votre progression, jouez dans ${nomNavigateur()}.`;
    } else if (vue === 'connexion' && document.querySelector('a[href="/login/google"]')) {
        texte = `Google refuse la connexion depuis ${appli}. Connectez-vous dans ${nomNavigateur()}.`;
    } else return;
    try { if (sessionStorage.getItem(CLE_FERME) === vue) return; } catch { /* stockage refusé */ }

    const bandeau = el('div', 'mt-bandeau-appli');
    const ouvrir = el('a', 'mt-bandeau-appli-ouvrir', 'Ouvrir');
    ouvrir.setAttribute('role', 'button');
    ouvrir.href = surAndroid() ? lienAndroid(adressePropre(window.location.href)) : '#';
    ouvrir.addEventListener('click', e => {
        if (!surAndroid()) {
            e.preventDefault();
            ouvrirAideNavigateur();
            return;
        }
        // Le navigateur ne s'est pas ouvert (lien refusé par l'appli) : on explique le geste
        setTimeout(() => { if (!document.hidden) ouvrirAideNavigateur(); }, 1500);
    });
    const fermer = el('button', 'mt-bandeau-appli-fermer', '×');
    fermer.type = 'button';
    fermer.setAttribute('aria-label', 'Fermer le bandeau');
    fermer.addEventListener('click', () => {
        try { sessionStorage.setItem(CLE_FERME, vue); } catch { /* il reviendra à la prochaine page */ }
        bandeau.remove();
    });
    bandeau.append(el('span', '', texte), ouvrir, fermer);
    const repere = document.querySelector('.frame-layer');
    if (repere) repere.after(bandeau); else document.body.prepend(bandeau);
}
