// Posé par /static/stockfish.js
declare const Stockfish: any;

/** Stockfish peut-il tourner ici ? Il partage sa mémoire entre plusieurs fils (SharedArrayBuffer), ce que les
 *  navigateurs réservent aux pages « isolées » (en-têtes de server/server.py). Le navigateur intégré d'une appli
 *  (Instagram…) n'isole pas toujours les pages : voir client/moteurSecours.ts. */
export function stockfishPossible(): boolean {
    return typeof SharedArrayBuffer !== 'undefined' && window.crossOriginIsolated !== false;
}

/** Charge Stockfish dans window.fsf. Rejette la promesse s'il ne peut pas démarrer. */
export function loadEngine(): Promise<void> {
    if (window['fsf'] || window['fsfLoading']) {
        return Promise.resolve();
    }
    if (!stockfishPossible()) return Promise.reject(new Error('SharedArrayBuffer indisponible'));

    window['fsfLoading'] = true;

    return new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = '/static/stockfish.js';
        script.async = true;

        script.onload = () => {
            if (typeof Stockfish === 'function') {
                // Stockfish() peut aussi planter tout de suite, hors de sa promesse : on le rattrape dans la nôtre
                Promise.resolve().then(() => Stockfish()).then((fsf: any) => {
                    window['fsfLoading'] = false;
                    // Arrivé trop tard (connexion lente) : le moteur de secours joue déjà cette partie
                    if (window['fsf']) {
                        fsf.terminate();
                        return;
                    }
                    fsf.addMessageListener((line: string) => {
                        if (window.onFSFline) {
                            window.onFSFline(line);
                        }
                    });
                    
                    window['fsf'] = fsf;
                    
                    resolve();
                }).catch(reject);
            } else {
                reject(new Error('Stockfish function not found after loading script.'));
            }
        };

        script.onerror = () => reject(new Error('Failed to load stockfish.js'));
        document.head.appendChild(script);
    });
}
