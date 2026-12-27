# Valutazione delle funzionalità geospaziali di MongoDB per la localizzazione rapida dei satelliti

Giulio Corradini, Big Data Analytics

## Abstract

Le foto del cielo al telescopio sono sempre più spesso attraversate dalle strisce dei satelliti. Per riconoscerli serve sapere quali satelliti attraversano un campo di ripresa durante una posa. In questo lavoro usiamo MongoDB come vista materializzata delle posizioni dei satelliti precalcolate dai TLE di un catalogo pubblico. Ogni documento descrive un satellite in un segmento di 30 secondi, e i satelliti sono divisi in fasce di quota per tenere conto della parallasse. Per la ricerca usiamo un indice geospaziale composto su fascia, istante e posizione nel cielo. Mettiamo alla prova il sistema fino a 34.6 milioni di documenti (18 ore di storico) su un solo computer. Con la forma della query e l’ordine dei campi dell’indice adatti al dato, la risposta arriva in 68 ms al p50 e non cresce con lo storico, fino a 18 ore. Per aggiornare i dati conviene costruire una collection nuova e sostituire la vecchia in un colpo solo: è la strategia più veloce e l’unica coerente per chi legge. Nel campo di ripresa, con una posa di 10 minuti, il database è circa tre volte più veloce del calcolo su richiesta, mentre sull’intero cielo visibile il calcolo su richiesta resta più veloce.

## Capitoli

- [1 Introduzione](01-introduzione.md)
- [2 MongoDB: come memorizza e cerca i documenti](02-mongodb.md)
- [3 Modellazione: dalla parallasse al documento](03-modellazione.md)
- [4 Ingestione, aggiornamento e cancellazione](04-ingestione.md)
- [5 Sperimentazione e risultati](05-sperimentazione.md)
- [6 Conclusioni](06-conclusioni.md)
- [Appendice A. Approfondimenti](appendice.md)
- [Bibliografia](bibliografia.md)
