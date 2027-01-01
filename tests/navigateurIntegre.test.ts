import { expect, test } from '@jest/globals';

import { evaluer } from '../client/moteurSecours';
import { adressePropre, appliHote, lienAndroid } from '../client/navigateurIntegre';

const IPHONE = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko)';
const ANDROID_WV = 'Mozilla/5.0 (Linux; Android 14; SM-S911B Build/UP1A.231005.007; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36';

test('on reconnaît les applis qui ouvrent le site dans leur propre fenêtre', () => {
    expect(appliHote(`${IPHONE} Mobile/22B83 Instagram 359.0.0.27.83 (iPhone15,2; iOS 18_1; fr_FR)`, false)).toBe('Instagram');
    expect(appliHote(`${ANDROID_WV} Instagram 359.0.0.59.89 Android (34/14)`, false)).toBe('Instagram');
    expect(appliHote(`${IPHONE} Mobile/22B83 [FBAN/FBIOS;FBAV/490.0.0.50.82]`, false)).toBe('Facebook');
    expect(appliHote(`${IPHONE} Mobile/22B83 musical_ly_37.0.0 BytedanceWebview/d8a21c6`, false)).toBe('TikTok');
    expect(appliHote(ANDROID_WV, false)).toBe('cette appli');
    expect(appliHote(`${IPHONE} Mobile/22B83`, false)).toBe('cette appli');
});

test('un vrai navigateur et l\'appli MATATAK installée ne sont pas dérangés', () => {
    expect(appliHote(`${IPHONE} Version/18.1 Mobile/15E148 Safari/604.1`, false)).toBeNull(); // Safari
    expect(appliHote(`${IPHONE} CriOS/131.0.0.0 Mobile/15E148 Safari/604.1`, false)).toBeNull(); // Chrome sur iPhone
    expect(appliHote('Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36', false)).toBeNull();
    expect(appliHote('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15', false)).toBeNull();
    expect(appliHote(`${IPHONE} Mobile/15E148`, true)).toBeNull(); // appli installée : pas de « Safari » non plus
});

test('le lien vers le navigateur garde la page et perd le suivi des réseaux', () => {
    const adresse = adressePropre('https://www.matatak.org/jouer?utm_source=ig&fbclid=abc&aventure=1#x');
    expect(adresse).toBe('https://www.matatak.org/jouer?aventure=1');
    expect(lienAndroid(adresse)).toBe('intent://www.matatak.org/jouer?aventure=1#Intent;scheme=https;action=android.intent.action.VIEW;category=android.intent.category.BROWSABLE;end');
});

test('moteur de secours : la position se juge au matériel, aux pions avancés et au Roi près de la Colline', () => {
    expect(evaluer('1kc1/1mm1/4/4/4/4/1MM1/1KC1 w - - 0 1')).toBe(0); // symétrique
    expect(evaluer('1kc1/1mm1/4/4/4/4/1MM1/1K2 w - - 0 1')).toBeLessThan(-500); // sans DYSKO
    expect(evaluer('1kc1/1mm1/4/4/4/1M2/2M1/1KC1 w - - 0 1')).toBeGreaterThan(0); // pion avancé
    expect(evaluer('1kc1/1mm1/4/4/4/1K2/1MM1/2C1 w - - 0 1')).toBeGreaterThan(0); // Roi en marche
});
