# Atualização para a v3.1.0: passo a passo

Esta atualização:
- **não altera o banco de dados** (não há migração);
- **não muda as dependências Python** (`requirements.txt` é o mesmo da v3.0.x);
- não exige recriar o servidor nem parear as estações de novo.

Basta trocar os arquivos do programa. Vale para quem está na v3.0.0 ou v3.0.1.

O que muda (detalhes em [RELEASE_NOTES_3.1.0.md](../RELEASE_NOTES_3.1.0.md)):

- a tela **Controle de Cirurgias** para de piscar e só troca os dados quando você pede;
- as cirurgias do dia abrem em uma janela (modal);
- relatórios **sintético** e **detalhado** para impressão ou PDF;
- nomes dos procedimentos lidos de `cod_proced` / `PROCEDIMENTO`.

> Os bundles do frontend (`src/static/dist`) já vêm prontos no repositório.
> **Node.js não é necessário** para atualizar nem para gerar o executável.

Opcional: para mudar o intervalo da releitura automática (padrão 15 minutos),
acrescente `SURGERY_REFRESH_MINUTES=30` ao `.env`.

---

## Qual versão você usa?

| Como o sistema é aberto | Seção |
|---|---|
| `Iniciar_Sistema_Rede.bat` ou `Iniciar_Sistema_Copia_Manual.bat` na pasta compartilhada | [A. Versão em rede](#a-versão-em-rede-pasta-compartilhada) |
| `PatientRegistration.exe` em uma pasta local, em um único computador | [B. Versão local](#b-versão-local-exe-em-um-computador) |
| `run_local.bat`, `run_network.bat` ou `linux/run_*.sh` (instalação Python) | [C. Instalação Python](#c-instalação-python-local-ou-servidor-lan) |

---

## 0. Gerar o executável (uma vez, no computador de build)

Necessário para as seções A e B.

1. Atualize o código: `git pull`, ou baixe o ZIP da versão 3.1.0.
2. Execute `build_exe_32bits.bat`. Não precisa de Node.js.
3. Resultado: `dist\Sistema32bits\PatientRegistration\`, com
   `PatientRegistration.exe`, `_internal\`, `build_manifest.json` (versão `3.1.0`),
   os dois BATs, `launcher_network.ps1` e `LEIA-ME_ACESSO_REDE.txt`.

---

## A. Versão em rede (pasta compartilhada)

**Não mexa em:** `_shared_data`, `.env`, `instance`, `logs`, `backup`,
`migration_backup`, `protected_pdfs`.

1. Gere o executável (seção 0).
2. Avise os usuários e evite novas aberturas durante a publicação.
3. Faça backup da pasta compartilhada: pelo menos o EXE, `_internal`,
   `build_manifest.json` e os BATs.
4. Na pasta compartilhada, **substitua** nesta ordem:
   1. `PatientRegistration.exe`;
   2. a pasta `_internal` **inteira** (apague a antiga e copie a nova);
   3. `Iniciar_Sistema_Rede.bat` e `Iniciar_Sistema_Copia_Manual.bat` (só o título mudou para v3.1.0);
   4. `launcher_network.ps1` e `LEIA-ME_ACESSO_REDE.txt`;
   5. **por último**, `build_manifest.json`.
5. Em uma estação de teste, clique em **Encerrar sistema** e abra de novo pelo
   `Iniciar_Sistema_Rede.bat`. O launcher copia a versão 3.1.0 sozinho.
6. Faça a [validação](#validação-após-atualizar) e libere as demais estações.

## B. Versão local (EXE em um computador)

**Não mexa em:** `.env`, `instance\` (banco `prontuario.db`), `logs\`.

1. Gere o executável (seção 0).
2. Clique em **Encerrar sistema**.
3. Faça backup da pasta, ou pelo menos de `instance\` e `.env`.
4. Substitua `PatientRegistration.exe`, a pasta `_internal` **inteira** e
   `build_manifest.json`. Se usa os BATs, substitua-os também.
5. Abra o sistema e faça a [validação](#validação-após-atualizar).

## C. Instalação Python (local ou servidor LAN)

**Não** execute `setup_windows.bat` de novo e não apague `.env` nem `instance`.

1. Pare o sistema.
2. Backup: copie `.env` e `instance\prontuario.db`.
3. Atualize o código:
   - com Git: `git pull`;
   - sem Git: copie os arquivos da v3.1.0 por cima, **exceto** `.env`, `instance`, `logs` e `.venv`.
     Inclua `src/services`, `src/templates/surgery_control`, `src/static/dist` e `src/static/icons`.
4. **Não é preciso** rodar `pip install`, porque as dependências não mudaram.
5. Inicie de novo com `run_local.bat` ou `run_network.bat`.
6. No modo LAN, as outras máquinas só precisam recarregar a página (Ctrl+F5).

---

## Validação após atualizar

1. Entre como **administrador** e abra **Controle de Cirurgias** (use Ctrl+F5 na primeira vez).
2. Confira se os **nomes dos procedimentos** aparecem. Se algum ainda mostrar
   *Procedimento não localizado*, verifique se o código existe em `tb_procedimentos_BC`
   e anote os avisos amarelos no topo da tela.
3. Clique em um dia do calendário: as cirurgias abrem em uma **janela**. Deixe-a aberta
   por um minuto; ela não deve fechar.
4. Clique em **Atualizar agora**: a tela não pisca; ao terminar aparece
   *Há dados novos do banco do CPAM* com o botão **Mostrar**.
5. Em **Relatórios para impressão**, gere o **Sintético** e o **Detalhado** do mês e use
   **Imprimir / Salvar em PDF**. Confira os totais com os da tela.
6. Gere um relatório de mais de 12 meses atrás: a página deve aguardar a leitura e
   depois mostrar o relatório.

> O relatório detalhado contém dados de pacientes: guarde ou descarte o papel e o PDF
> conforme as regras do serviço.

## Como voltar para a versão anterior

Como o banco não muda, basta restaurar o backup: EXE, `_internal` e
`build_manifest.json`, ou o código no caso da instalação Python.
