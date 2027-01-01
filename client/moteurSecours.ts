// Moteur de secours (01/01/2027) : l'ordinateur joue même là où Stockfish ne peut pas tourner.
//
// stockfish.wasm a besoin de SharedArrayBuffer, que les navigateurs n'accordent qu'aux pages « isolées ». Le
// navigateur intégré d'une appli (Instagram, Facebook, TikTok…) ne l'accorde pas toujours : le moteur ne
// démarrait pas et l'ordinateur ne jouait jamais, dès la première partie des joueurs venus d'Instagram.
//
// Ce moteur-ci cherche ses coups avec ffish (déjà chargé pour les coups légaux, sans SharedArrayBuffer). Il parle
// UCI comme window.fsf : client/roundCtrl.ts ne voit pas la différence. Il est moins fort que Stockfish aux
// niveaux élevés, proche de lui aux premiers.

import type { Board, FairyStockfish } from 'ffish-es6';

/** Ce que roundCtrl utilise de window.fsf. */
export interface MoteurUci { postMessage(commande: string): void }

// Valeur des Personnages (lettres de variants.ini), d'après leurs déplacements ; un pion des échecs = 100
const VALEURS: Record<string, number> = {
    a: 100, b: 140, c: 600, d: 900, e: 80, f: 120, g: 170, h: 400, i: 500, j: 100, l: 150, m: 180, n: 290, o: 330,
    p: 80, q: 190, r: 230, s: 300, t: 450, u: 180, v: 150, w: 580, x: 720, y: 850, z: 470, k: 0,
};
const PIONS = 'abefgjlmpquv'; // ils se transforment au bout du plateau (promotionPawnTypes)
const GAGNE = 100000;
const PAUSE = 12; // ms de calcul d'affilée avant de rendre la main à la page (horloge, animations)

/** Force selon le « Skill Level » demandé (LVL_SKILL de roundCtrl, −20 à 20) : profondeur, hasard (en centièmes
 *  de pion) ajouté à chaque coup, et temps de calcul maximal en ms. Réglé en faisant jouer ce moteur contre
 *  Stockfish au même niveau (petit plateau, 20 parties par réglage) : à égalité ou presque aux niveaux 1 à 10,
 *  ceux des nouveaux joueurs ; moins fort que lui au-delà. */
export function reglages(skill: number): { profondeur: number, hasard: number, temps: number } {
    if (skill <= -17) return { profondeur: 1, hasard: 1000, temps: 300 }; // niveaux 1 et 2
    if (skill <= -11) return { profondeur: 1, hasard: 600, temps: 300 }; // 3 et 4
    if (skill <= -5) return { profondeur: 1, hasard: 350, temps: 300 }; // 5 et 6
    if (skill <= -1) return { profondeur: 2, hasard: 200, temps: 600 }; // 7 et 8
    if (skill <= 1) return { profondeur: 3, hasard: 80, temps: 1000 }; // 9 et 10
    if (skill <= 5) return { profondeur: 4, hasard: 20, temps: 1500 }; // 11 à 13
    return { profondeur: 6, hasard: 0, temps: 2500 };
}

/** La position vue par les Blancs : matériel, pions avancés, Roi proche de la Colline (les 4 cases du centre). */
export function evaluer(fen: string): number {
    const rangees = fen.split(' ', 1)[0].split('[', 1)[0].split('/');
    const hauteur = rangees.length;
    let total = 0;
    for (let y = 0; y < hauteur; y++) {
        let x = 0;
        const rois: [number, number][] = []; // [colonne, signe] : il faut la largeur, connue en fin de rangée
        for (const c of rangees[y]) {
            if (c >= '0' && c <= '9') { x += Number(c); continue; }
            const lettre = c.toLowerCase();
            if (!(lettre in VALEURS)) continue; // « + » ou « ~ »
            const blanc = c !== lettre;
            const signe = blanc ? 1 : -1;
            total += signe * VALEURS[lettre];
            if (lettre === 'k') rois.push([x, signe]);
            else if (PIONS.includes(lettre)) total += signe * 6 * (blanc ? hauteur - 1 - y : y);
            x++;
        }
        for (const [colonne, signe] of rois) {
            const dx = Math.abs(colonne - (x - 1) / 2) - 0.5, dy = Math.abs(y - (hauteur - 1) / 2) - 0.5;
            total -= signe * 22 * Math.max(dx, dy);
        }
    }
    return total;
}

class TempsEcoule extends Error {}

export class Recherche {
    private echeance = Infinity;
    constructor(private board: Board) {}

    /** Partie finie (mat, Colline, Patatrak, nulle), vue par le joueur au trait ; null si elle continue. */
    private fin(reste: number): number | null {
        if (!this.board.isGameOver()) return null;
        const res = this.board.result();
        if (res !== '1-0' && res !== '0-1') return 0;
        const gagne = (res === '1-0') === this.board.turn(); // turn() : vrai si les Blancs ont le trait
        return gagne ? GAGNE + reste : -GAGNE - reste; // un gain plus proche vaut plus
    }

    private coups(): string[] {
        const coups = this.board.legalMoves().split(' ').filter(c => c);
        // Les prises d'abord : l'élagage coupe bien plus tôt
        const prises = new Set(coups.filter(c => this.board.isCapture(c)));
        return prises.size ? [...prises, ...coups.filter(c => !prises.has(c))] : coups;
    }

    private statique(): number {
        const v = evaluer(this.board.fen());
        return this.board.turn() ? v : -v;
    }

    private chercher(profondeur: number, alpha: number, beta: number): number {
        if (performance.now() > this.echeance) throw new TempsEcoule();
        const fin = this.fin(profondeur);
        if (fin !== null) return fin;
        // Au bout : on finit les échanges (2 prises au plus), sinon une prise défendue paraît gratuite
        const calme = profondeur <= 0;
        if (calme) {
            const v = this.statique();
            if (v >= beta || profondeur <= -2) return v;
            alpha = Math.max(alpha, v);
        }
        for (const coup of this.coups()) {
            if (calme && !this.board.isCapture(coup)) break; // les prises sont devant
            this.board.push(coup);
            let v: number;
            try { v = -this.chercher(profondeur - 1, -beta, -alpha); } finally { this.board.pop(); }
            if (v >= beta) return v;
            alpha = Math.max(alpha, v);
        }
        return alpha;
    }

    /** Le coup choisi, ou null s'il n'y en a pas. De plus en plus profond tant que le temps le permet. */
    async choisir(profondeur: number, hasard: number, temps: number, alea: () => number = Math.random): Promise<string | null> {
        let coups = this.coups();
        if (coups.length <= 1) return coups[0] ?? null;
        const bonus = new Map(coups.map(c => [c, (alea() - 0.5) * 2 * hasard]));
        this.echeance = performance.now() + temps;
        let choix = coups[0];
        let pause = performance.now() + PAUSE;
        for (let p = 1; p <= profondeur; p++) {
            const notes = new Map<string, number>();
            let meilleur = -Infinity;
            try {
                for (const coup of coups) {
                    this.board.push(coup);
                    try {
                        // Assez large pour que le hasard puisse faire préférer un coup un peu moins bon
                        const note = -this.chercher(p - 1, -Infinity, -(meilleur - 2 * hasard - 1));
                        notes.set(coup, note);
                        meilleur = Math.max(meilleur, note);
                    } finally { this.board.pop(); }
                    if (performance.now() > pause) {
                        await new Promise(r => setTimeout(r, 0));
                        pause = performance.now() + PAUSE;
                    }
                }
            } catch (e) {
                if (!(e instanceof TempsEcoule)) throw e;
                break; // profondeur inachevée : on garde le choix de la précédente
            }
            // Un gain immédiat se joue à tous les niveaux, comme avec Stockfish (roundCtrl, mate1)
            const note = (c: string) => notes.get(c)! + (Math.abs(notes.get(c)!) >= GAGNE ? 0 : bonus.get(c)!);
            coups = [...coups].sort((a, b) => note(b) - note(a));
            choix = coups[0];
            if (Math.abs(notes.get(choix)!) >= GAGNE) break; // gagné ou perdu : inutile de chercher plus loin
        }
        return choix;
    }
}

/** Un « Stockfish » de secours : mêmes commandes UCI (celles de roundCtrl), réponses données à `recevoir`. */
export function moteurSecours(ffish: FairyStockfish, recevoir: (ligne: string) => void): MoteurUci {
    let variante = 'matatakmini';
    let skill = 0;
    let fen = '', coups = '';
    // Réponses après coup, dans l'ordre, comme le vrai moteur (qui vit dans un autre fil)
    const dire = (ligne: string) => { setTimeout(() => recevoir(ligne), 0); };

    async function aller(commande: string) {
        const { profondeur, hasard, temps } = reglages(skill);
        const permis = Number(/movetime (\d+)/.exec(commande)?.[1] ?? temps);
        const board = new ffish.Board(variante, fen);
        let coup: string | null = null;
        try {
            if (coups) board.pushMoves(coups);
            coup = await new Recherche(board).choisir(profondeur, hasard, Math.min(temps, permis));
        } finally {
            board.delete();
        }
        recevoir(`bestmove ${coup ?? '(none)'}`);
    }

    dire('Fairy-Stockfish (moteur de secours)'); // la ligne de version lance l'échange (roundCtrl, onFSFline)
    return {
        postMessage(commande: string) {
            if (commande === 'uci') {
                dire('option name UCI_Variant type combo var matatak var matatakmini');
                dire('uciok');
            } else if (commande === 'isready') {
                dire('readyok');
            } else if (commande.startsWith('setoption name UCI_Variant value ')) {
                variante = commande.split(' value ')[1];
            } else if (commande.startsWith('setoption name Skill Level value ')) {
                skill = Number(commande.split(' value ')[1]);
            } else if (commande.startsWith('position fen ')) {
                const [position, suite] = commande.slice('position fen '.length).split(' moves');
                fen = position.trim();
                coups = (suite ?? '').trim();
            } else if (commande.startsWith('go')) {
                aller(commande).catch(e => { console.error(e); recevoir('bestmove (none)'); });
            }
        },
    };
}
