# Notas de versão — 3.1.0 (dezembro de 2026)

Melhorias na tela **Controle de Cirurgias** (administradores, Access somente leitura).

## Para os usuários

- **A tela não pisca mais.** Com os dados na tela, nada é trocado sozinho:
  - a releitura automática passou de 5 para **15 minutos**;
  - durante a releitura, só um aviso no topo é atualizado;
  - ao terminar, aparece **"Há dados novos do banco do CPAM · Mostrar"**. Você escolhe quando atualizar.
- **Clique no dia abre uma janela (modal)** com as cirurgias daquela data, sem sair do
  calendário. A janela continua aberta durante as atualizações e tem o botão **Imprimir este dia**.
- **Nomes dos procedimentos corrigidos:** são lidos de `tb_procedimentos_BC`, colunas
  `cod_proced` (código) e `PROCEDIMENTO` (nome). Zeros à esquerda e pontuação no código
  não impedem a correspondência.
- **Relatórios para impressão** (ou PDF), na seção *Relatórios para impressão*:
  - **Sintético:** totais por status, por médico solicitante, por procedimento e
    cancelamentos por motivo. Não identifica pacientes.
  - **Detalhado:** cirurgias por data programada, com prontuário, paciente, cadastro,
    médico, procedimento, observações, status e motivo. **Contém dados de pacientes.**
  - Período de até 24 meses, com filtro por status. A impressão sai em A4 paisagem.
  - Se o período ainda não foi carregado, a página aguarda a leitura; o relatório não
    sai pela metade. Cirurgias sem data programada são apenas contadas.

## Técnico

- Sem migração de banco e sem novas dependências. O Access continua somente leitura.
- Novas rotas, ambas restritas a administradores: `GET /controle-cirurgias/estado`
  (fragmento de status) e `GET /controle-cirurgias/relatorio`.
- `tb_procedimentos_BC` passa a ser lida inteira (apenas as duas colunas), com cache de
  24 h; **Atualizar agora** força a releitura. A comparação dos códigos é feita em memória.
- A releitura automática preserva os períodos antigos já carregados.
- Depois de uma falha com dados na tela, a nova tentativa automática espera o intervalo
  normal; um período antigo que falhou oferece **Tentar carregar o período**.
- Relatório detalhado limitado a 3.000 linhas, com aviso de relatório incompleto.
- Variável opcional nova no `.env`:

  | Variável | Padrão | Efeito |
  |---|---|---|
  | `SURGERY_REFRESH_MINUTES` | `15` | intervalo mínimo para a releitura automática (mínimo 1) |

## Limitações

- Testado com Access **simulado** (testes automatizados e navegador headless). Falta
  confirmar no banco real os nomes dos procedimentos e a impressão na impressora do setor.
- A releitura automática só acontece quando alguém abre ou navega na tela; uma tela
  parada não busca dados novos sozinha. O horário da última leitura fica no topo.
