// ==UserScript==
// @name         running-deals: captura de adidas.com.ar
// @namespace    running-deals
// @version      0.1.0
// @description  Lee el precio de la página de producto que abriste a mano y lo envía a tu Supabase. No hace requests a adidas.
// @match        https://www.adidas.com.ar/*
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @connect      supabase.co
// @run-at       document-idle
// @noframes
// ==/UserScript==
//
// ARCHIVO GENERADO por scripts/build_userscript.py a partir de userscripts/src/. No editar a mano.
//
// Qué hace: cuando abrís un producto en adidas.com.ar, espera a que la página cargue, arma una
// whitelist de datos de producto (código, nombre, precios, talles) y la inserta en la tabla
// manual_captures de tu Supabase con la publishable key. Nada más sale del navegador: ni el blob
// embebido entero, ni nodos JSON-LD que no sean Product, ni datos de tu cuenta.
// Nunca pide páginas a adidas.com.ar ni navega por su cuenta.
