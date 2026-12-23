# Notas de versão — 3.2.0 (dezembro de 2026)

## Para os usuários

- **As solicitações de cirurgia voltam a aparecer nos outros computadores.** As que ficaram
  paradas são reenviadas sozinhas quando o computador que as criou abre a versão nova. Não é
  preciso digitar de novo.
- **Controle de Cirurgias abre com a última leitura** e atualiza em segundo plano. A primeira
  carga em cada computador ainda depende da rede; a tela mostra o andamento da cópia e os tempos.
- **Relatório de cirurgias com opções:** escolha as colunas do detalhado e filtre por um ou mais
  médicos, procedimentos e motivos de cancelamento. As colunas ficam lembradas no navegador.
- **Ao usar Tab, a página acompanha o campo.** Os botões da solicitação não ficam mais atrás do rodapé.

## Para o administrador

- **Histórico Sync** mostra a pasta usada, o que falta enviar, a situação de cada computador e o
  motivo de cada problema. **Reparar sincronização** relê a pasta quando faltam arquivos ou há
  números repetidos; não apaga nada.
- O indicador diferencia *Sem acesso à pasta de rede*, *Envio bloqueado* e *Sincronização parcial*.

## Técnico

- **Causa principal:** itens novos eram publicados sem paciente, especialidade e autor. A referência
  era lida do relacionamento do SQLAlchemy, ainda vazio antes do `flush`; agora vem da chave
  estrangeira. As outras estações recusavam o evento e paravam de ler a estação de origem.
- Os itens publicados incompletos são reenviados uma vez, preservando a versão de cada campo.
- Itens equivalentes criados em duas estações são unidos (`sync_entity_aliases`); revisões de PDF
  repetidas são renumeradas da mesma forma em todas.
- Um evento que não pode ser aplicado vai para `sync_retry_events` e a leitura continua. A falha de
  uma estação não bloqueia as demais.
- Corrigida a "Colisão de sequência" após fechar o sistema durante um envio. Banco restaurado ou
  perfil clonado passa a publicar com nova identidade.
- As duas tabelas novas são locais e criadas automaticamente (migração `013_sync_resilience`). O
  formato dos eventos, o `.env` e as dependências não mudam.
- Última leitura do Access em `instance/access_cache/cirurgias-leitura.json.gz`. Contém dados de
  pacientes, como a cópia do banco que já ficava nessa pasta.

## Limitações

- Testado em Linux com dados sintéticos. **O executável Windows desta versão ainda não foi gerado
  nem validado**; faltam também a pasta de rede, o Access real e a impressão.
