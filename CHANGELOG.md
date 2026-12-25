# Novidades

Versões no formato **grande.melhoria.correção** (ex.: 1.2.3): correção de erro sobe o último número,
funcionalidade nova sobe o do meio, mudança grande sobe o primeiro.

## 0.16.0 — controle de cheques (opcional)
- **Configurações → Cheques:** ligue ou desligue o controle. Vem **desligado**; desligar só esconde a tela e os avisos, sem apagar nada nem mudar os totais.
- **Tela nova "Cheques":** quanto você tem guardado em cheque, de quem recebeu, para quem passou e o caminho completo de cada um.
- **Registrar cheque:** valor, de quem recebeu, quem emitiu, banco, número, emissão, "bom para", se **pode ser repassado** e se já está **assinado no verso**. Conta como entrada no dia em que você recebe.
- **Pagar com cheque:** use um ou mais cheques e complete em dinheiro; vira **um gasto só**. Se os cheques passarem do valor, o troco entra no dinheiro em mãos.
- **Depositar:** quando o crédito aparece no extrato, o app oferece ligar os dois, para o valor não contar duas vezes. Vale também para vários cheques num crédito só.
- **Cheque devolvido:** a entrada é desfeita, o gasto pago com ele diminui e o app mostra de quem cobrar. Dá para guardar de novo ou encerrar.
- **Prazos:** 30 dias da emissão para apresentar (60 se for de outra praça) e mais 6 meses até prescrever. O aviso aparece em Pendências, na Visão geral.
- O último passo de cada cheque pode ser desfeito.
- **Gastos mais limpa:** sem dinheiro esperando saída, a tela abre direto nos totais, e **Dinheiro físico** vira uma linha fechada no fim. Quando entra um saque ou dinheiro recebido, o quadro volta ao topo.
- Corrigido: com o tema fixo em Claro e o computador no Escuro (ou o contrário), o app abria com textos e números quase invisíveis até trocar de tela.

## 0.15.0 — dinheiro físico: para onde foi cada saque, e o que entrou em mãos
- **Saque reconhecido sozinho** pelo tipo de operação que o banco informa ou pelo texto do extrato. Se o banco usar outro nome, abra o lançamento e clique em **Isto foi um saque em dinheiro** (ou crie a regra "sempre que aparecer este nome" com a categoria **Saque**).
- **Gastos → Dinheiro físico:** um total só a dar saída, com a descrição de quanto veio de saques e quanto de dinheiro recebido. Diga para onde foi, em quantas partes precisar e em dias diferentes; o total só zera quando a soma dá o valor exato. O app usa primeiro o dinheiro de saque, e o detalhe do gasto mostra de onde ele saiu.
- **O que falta não some:** o aviso **Falta dar saída** fica no menu em todas as telas (e em Pendências, na Visão geral) e muda na hora a cada lançamento. O dinheiro de saque sem saída conta nos gastos como **Saque sem destino**.
- **Entradas → Registrar dinheiro recebido:** valor, dia e de quem foi. O valor entra no total a dar saída e só vira gasto quando você gasta.
- **O dinheiro em mãos nunca fica negativo:** a saída não pode passar do que havia naquele dia (contando o que já foi gasto depois). O app diz a partir de que dia o valor cabe.
- **Últimos lançamentos em dinheiro e extrato** (Gastos → Dinheiro físico): tudo o que você lançou, com o saldo em mãos depois de cada movimento.
- **Categoria nova "Pagamento a pessoa":** para quando você pagou alguém por algo genérico. Conta como gasto e, em dinheiro, pede o nome de quem recebeu.
- **Configurações → Categorias:** veja as categorias, quantos lançamentos cada uma tem, crie novas e desative as que não usa. **Desativar vale dali para a frente:** a categoria some das listas e as regras não a usam mais em lançamentos novos, mas o que já estava nela não muda (para mudar, corrija o lançamento à mão). Dá para reativar. As que o próprio app usa ficam sempre ativas.
- **Entradas e saídas com categorias separadas:** ao corrigir uma saída, aparecem só categorias de saída; numa entrada, as de entrada, e as de saída como "Reembolso de…" (o reembolso continua abatendo o gasto). Categoria de entrada criada por você conta como renda.
- **Tela nova "Pessoas":** uma ficha só (nome completo) para entradas e gastos em dinheiro, vendas e empréstimos. Ao digitar um nome parecido com o de alguém que já existe ("Fulano Ciclano" quando há "Fulano"), o app pergunta se é a mesma pessoa e pode completar o nome. Corrigir o nome na ficha corrige em todo lugar.
- Corrigido: o botão **Nova pessoa**, em Nova venda, dava erro. Agora o nome novo é digitado direto no campo.
- **Data de início do controle** (Gastos → Dinheiro físico): saque anterior a ela conta como gasto comum (**Saque antigo**) e não pede saída. Começa no dia 1 do mês em que esta versão é aberta pela primeira vez; dá para mudar quando quiser, e o total dos gastos não muda.
- Ao atualizar, os saques que já estavam no app (em "Outros") passam a ser reconhecidos.
- Moradia, Lazer, Educação, Viagem e Presentes e doações aparecem na lista de categorias desde a instalação.

## 0.14.1 — tela Produtos abre em instalação nova
- Corrigido: a tela **Produtos** não abria para quem ainda não tinha ligado nenhuma compra a um produto (toda instalação nova).
- Dados de demonstração: as compras de exemplo agora aparecem na tela Produtos.

## 0.14.0 — tela Produtos: cada compra com total, parcelas, pagamento e local
- **Tela nova "Produtos"** (Dia a dia): uma linha por compra, com todas as parcelas juntas: produto, loja, tipo de local (**Online**, **Loja física** ou **Particular**), data da compra, forma de pagamento, **valor total** (parcela × nº de parcelas, mesmo as que o banco ainda não mandou), quantas parcelas já foram pagas e **quanto falta**. No topo: **Comprei** no ano (valor cheio das compras feitas no ano), **Paguei** no ano (parcelas que caíram no ano) e **Ainda falta pagar**. A seta de cada compra abre as parcelas.
- **Forma de pagamento** agora diz o meio e o banco: "Crédito Inter · final 1234", "Pix · Inter", "Débito · Wise". O nome do cartão ("GOLD") saiu. Em Produtos → **Apelidos dos cartões** dá para dar um nome a cada final (o Inter cria um cartão virtual por loja).
- **Uma compra, um produto:** o vínculo agora é pela compra (cartão + dia da compra + nº de parcelas), não por "loja + valor". Vincular de novo **troca** o produto em vez de criar um segundo vínculo, e outra compra com parcela de mesmo valor não é mais pega por engano. Os vínculos antigos foram convertidos sozinhos (o HD vinculado duas vezes virou um só).
- **Compra cancelada:** marque "Compra cancelada (o valor foi estornado)" e as parcelas saem dos gastos (nova categoria **Compra cancelada**, fora dos gastos), mas a compra continua listada em Produtos.
- **Categoria única:** "Compras online" passou a se chamar **Compra de produtos**; online ou loja física é o campo "Tipo de local" da compra. Lançamentos, regras e vínculos antigos foram renomeados sozinhos.
- **Mercado Livre não cai mais em "Mercado":** a regra de lojas online vem antes da de supermercado e reconhece "MERCADO MERCADOLIVRE" e "MERCADOPAGO EBAZARCO". Pix pelo Mercado Pago (pode ser qualquer loja) não vira mais supermercado.
- A regra "sempre que aparecer este nome" de uma compra no cartão sugere só a loja ("mercadolivre mercadol"), sem a cidade, que muda de uma compra para outra.
- Vincular, trocar e desvincular produto pedem confirmação e entram no **Histórico de correções**, com Desfazer. No detalhe de um lançamento há o botão **Dizer qual produto foi esta compra**.

## 0.13.3 — o painel não mostra mais erro vermelho durante a atualização
- **Causa do erro corrigida:** enquanto a sincronização rodava, os lançamentos novos ficavam sem categoria por alguns instantes e a tela de Gastos quebrava com `TypeError: '<' not supported between instances of 'float' and 'str'`. Agora esses lançamentos entram como "Outros" até as regras rodarem, e a tela abre normalmente com os dados da última atualização.
- **Proteção geral:** se qualquer tela falhar, o painel tenta de novo sozinho uma vez e, se continuar falhando, mostra um aviso simples ("Esta tela não conseguiu carregar agora… seus dados estão guardados") com o botão **Tentar de novo**, em vez do erro técnico. O que já carregou continua na tela; o detalhe técnico fica numa seção fechada e no `erros.log`.
- As telas passaram para `financas/ui/painel.py`; `financas/ui/app.py` virou a porta de entrada com a proteção (o comando de abrir o painel não muda).

## 0.13.2 — novo modelo da fatura da Cesama
- **Contas de consumo:** o app lê o novo modelo da fatura da Cesama ("Documento auxiliar de nota fiscal de água e saneamento eletrônica", a partir da referência 10/2026). Antes, recusava com "não encontrei o mês de referência e o valor na fatura". O modelo antigo continua funcionando.
- O modelo novo não informa as datas das leituras nem a tarifa fixa; esses campos ficam vazios.

## 0.13.1 — fundos casados pelo valor; cripto: investido e vale hoje por extenso
- **Fundos:** aplicações sem o nome do fundo no extrato (TED "APLICAÇÃO FUNDOS") agora são ligadas sozinhas pelo valor e pela data quando só um fundo fecha a conta (saldo de hoje + resgates − aplicações já conhecidas ≈ essas aplicações), inclusive fundo já resgatado inteiro. Só pergunta quando mais de um fundo serve, sugerindo o mais provável, e não sugere mais um fundo que não fecha a conta.
- **Fundos:** uma confirmação feita para um fundo que depois foi resgatado inteiro continua valendo (antes, o app voltava a perguntar).
- Em "Compra a compra", cada compra mostra escrito **Investido R$ … (US$ …)** e **Vale hoje R$ … (US$ …)**, sem depender da coluna da direita (que some em janela estreita).

## 0.13.0 — confirmar e desfazer correções; cripto compra a compra
- **Confirmação antes de salvar** qualquer troca de categoria (no detalhe do lançamento e em Gastos → Corrigir): aparece o lançamento, a categoria de hoje, a que vai ficar e para quais lançamentos vale. Avisa quando a saída vai **sair dos gastos** (ou passar a contar). Só **Confirmar e salvar** grava; **Voltar e corrigir** não grava nada.
- **Registrar empréstimo** também pede confirmação: mostra a saída, o valor e a pessoa antes de gravar.
- **Histórico de correções** (Gastos → Corrigir e organizar): toda troca de categoria, regra "sempre que aparecer este nome" e empréstimo registrado a partir de uma saída fica listada, com **Desfazer**. Desfazer devolve exatamente o que era antes (e apaga o empréstimo, se for o caso), sem precisar voltar um backup. O histórico começa nesta versão.
- **Voltar à categoria automática** no detalhe do lançamento: apaga a sua correção daquele lançamento (também com confirmação e Desfazer).
- **Cripto compra a compra**: no cartão de cada moeda (Investimentos), "Compra a compra" lista cada compra que você ainda tem e quanto **só ela** ganhou ou perdeu, em real e em dólar (ex.: só a compra de BTC do mês passado). As vendas saem das compras mais antigas primeiro. O custo em real usa o dólar que você pagou ao converter reais na Binance.
- **Um gasto não pode mais virar Investimento**: a opção some da lista para saídas que contam como gasto, e o app recusa também por regra. Aportes que as regras já reconhecem (CDB, XP, Gowd…) e entradas continuam podendo ser Investimento.

## 0.12.1 — Gastos e Entradas por mês de calendário
- Em **Gastos**, **Entradas** e na **Visão geral**, os períodos agora são meses de calendário: **Mês atual** (no lugar de 1m) vai do dia 1 até hoje, **3m** é o mês atual e os 2 anteriores inteiros (em dezembro: outubro, novembro e dezembro), e assim por diante em 6m e 1 ano. Antes, 1m pegava do mesmo dia do mês passado até hoje e misturava dois meses.
- Volta o botão **Mês passado**: o mês anterior inteiro, fechado (dia 1 ao último dia).
- A comparação com a média usa os mesmos dias: Mês atual no dia 6 compara com os dias 1 a 6 dos 3 meses anteriores; Mês passado compara com os 3 meses fechados antes dele.
- **Investimentos** continua contando para trás a partir de hoje (rendimento de 1 mês = últimos 30 dias).

## 0.12.0 — os mesmos períodos em Gastos, Entradas e Investimentos
- **Gastos**, **Entradas** e **Investimentos** agora usam os mesmos períodos: **1m · 3m · 6m · 1 ano · YTD · Desde o início · Personalizado**. 1m, 3m, 6m e 1 ano contam para trás a partir de hoje (1m = do mesmo dia do mês passado até hoje); YTD é desde 1º de janeiro; Personalizado abre o calendário (em Gastos e Entradas, um campo "De / até" com dias).
- Novo período **3m** também em Investimentos.
- Em Gastos e Entradas, 1m e 3m comparam o total com a média dos 3 períodos iguais logo antes (ex.: 1m contra os 3 meses anteriores). Os outros períodos mostram a média por mês.
- A **Visão geral** usa a mesma lista (menos Personalizado), e "Ver os lançamentos em Gastos" continua abrindo Gastos no mesmo período, com o mesmo total.
- Saem "Este mês", "Mês passado", "3 meses", "12 meses" e "Outro período".

## 0.11.2 — sincronizar sem travar o app; empréstimo pelo lugar certo; restaurar backup
- **Empréstimo concedido** ao corrigir uma saída (no detalhe do lançamento ou em Gastos → Corrigir): nada é gravado na hora. O app abre **Empréstimos e vendas → Novo empréstimo** com essa saída já escolhida (e o seu comentário como observação) para você completar pessoa, juros e devolução; só **Registrar empréstimo** grava. Antes, a saída só mudava de categoria e sumia dos gastos sem virar empréstimo. Empréstimo também não vira mais regra "sempre que aparecer este nome".
- **Restaurar um backup:** ao escolher um backup em **Ver dados de**, aparece o botão **Restaurar este backup** na barra lateral. Pede confirmação, guarda antes os dados atuais num backup "antes de restaurar" (dá para voltar) e traz de volta também os PDFs de contas que não existem mais.
- Corrigido: dois backups criados no mesmo segundo faziam o segundo apagar o primeiro.
- Corrigido: trocar de tela durante **Sincronizar tudo** deixava o app esbranquiçado e terminava em "database is locked". Agora a sincronização roda em segundo plano: dá para usar as outras telas enquanto ela trabalha, e todas mostram um aviso com o que está acontecendo (ex.: "Binance: buscando saldos e histórico…"). Ao terminar, os dados são recarregados e aparece um aviso de conclusão.
- Pluggy instável (erros 500/502/503/504, demora ou queda de conexão): o app espera e **tenta de novo até 3 vezes** (5 s e 15 s), avisando na tela: "A Pluggy está instável (erro 502). Tentando de novo em 5 s — tentativa 2 de 3." Se não resolver, explica que o problema é do lado da Pluggy.
- Em **Sincronizar**, o resultado da última sincronização mostra o passo a passo do que aconteceu.
- Corrigido: o horário do **Histórico** de sincronizações (e o "criada em" das suas regras) aparecia 3 horas adiantado, em UTC; agora aparece no horário do computador. O aviso "Última sincronização que deu certo" também deixa de mostrar o dia seguinte para sincronizações feitas depois das 21h.
- O banco passa a usar o modo WAL (as telas leem enquanto a sincronização grava) e espera até 30 s, em vez de 5, quando duas gravações coincidem.

## 0.11.1 — gasto pendente não duplica mais
- Corrigido: compra no cartão (ou Pix) aparecia **duas vezes** quando a fatura fechava. O banco manda primeiro a versão **pendente** e depois a **confirmada** com outro código; agora, ao sincronizar, o pendente que o banco deixou de enviar é apagado, e o que você editou nele (categoria, tag, produto, comentário) passa para a versão confirmada.

## 0.11.0 — renda fixa título a título
- Em **Investimentos**, novo bloco **Como cada investimento está indo**: para cada título, quanto foi aplicado, quanto rendeu até hoje (líquido e ao ano), o CDI do mesmo período, quanto sai **se resgatar hoje** (já sem IR e IOF), quanto sai **numa data que você escolhe** e **no vencimento**, também em dinheiro de hoje.
- **Organizar os investimentos:** ordenar por maior valor, maior/menor rendimento (% ao ano ou R$), vencimento mais próximo/distante ou aplicação mais recente; filtrar por tipo (CDB e CRI, Tesouro, Fundos, Cripto), indexador (Prefixado, CDI, IPCA), liquidez (resgate livre ou só no vencimento) e instituição (Inter, XP, Binance). "Cripto" mostra ou esconde o bloco da Binance.
- Prefixados calculados por dias úteis/252 (confere centavo a centavo com a XP); CDI e IPCA futuros pelo **Boletim Focus** do Banco Central, consultado só para leitura e guardado em `mercado.json` (sem internet, usa a última cópia).
- Tesouro: mostra o preço de mercado de hoje ao lado do valor pela taxa contratada. Renda+: projeta até o início das parcelas. CDB com carência: avisa que não há resgate antes do vencimento.
- **Fundos:** a corretora não manda o valor aplicado, então o painel lê as aplicações e os resgates (com o IR) no **extrato da conta da XP** e mostra, como a corretora, o **saldo** e o **valor aplicado do que continua no fundo** (com resgate, calculado a partir do IR que ela informa), o **já resgatado** (com quanto era ganho) e o total desde o início: quanto rendeu (líquido, bruto e ao ano) e quanto o mesmo dinheiro teria rendido no CDI. Quando o extrato corta o nome do fundo, o painel pergunta uma vez de qual fundo são as aplicações para aquele banco e lembra (dá para desfazer). Também mostra o rendimento de 12 meses do fundo, quando informado.
- A sincronização da Pluggy passa a guardar o registro completo de cada título (taxa, aplicado, impostos), sem número de conta nem titular. Sincronize uma vez para o bloco aparecer.
- Corrigido: em conexões MeuPluggy, o nome do cartão (ex.: "GOLD") podia virar o nome da instituição e duplicar investimentos no total.
- **Binance, novo bloco "Binance: como está indo"** (só leitura, com a mesma chave):
  - **depositado e sacado em reais** (Pix/TED), ganho total, rendimento ao ano e quanto o mesmo dinheiro teria rendido no CDI;
  - **por moeda, em real e em dólar:** preço médio e preço de hoje nas duas moedas, resultado em R$ e em US$ (com etiqueta "ganhando em real, perdendo em dólar" quando divergem), o dólar de hoje × o dólar médio das suas compras, o já realizado nas vendas e a variação do preço em 1, 7 e 30 dias; no topo da Binance, o resultado de cada moeda aparece separado (em real e em dólar), sem somar moedas diferentes; o total também aparece em dólar;
  - **dólar médio de compra × dólar de hoje**, por moeda e no total;
  - **momento de compra** (regra do dono, pela cotação em dólar comparada ao preço médio em dólar): abaixo do médio, "Momento de compra por preço atual estar menor que o preço médio"; 10% ou mais abaixo, "Momento ideal de compra por preço atual estar X% menor que o preço médio";
  - **as moedas ficam na mesma lista dos títulos e fundos** ("Organizar os investimentos"): ordenam e filtram junto; ganham a ordem "Cripto mais abaixo do preço médio" e o filtro "Cripto: situação";
  - **imposto de renda:** vendas por mês (com aviso acima de R$ 35 mil; trocar cripto por cripto conta como venda) e bens e direitos em 31/12 pelo custo de aquisição, para conferir com o contador;
  - **histórico:** os últimos 30 dias da Binance entram no gráfico de patrimônio, dia a dia.
  - **Preço médio do que você tem hoje:** quando a moeda é vendida (quase) toda, as compras seguintes recomeçam a conta, e o cartão mostra "compras desde". Se uma venda aparece sem compra antes, o painel escolhe, moeda a moeda, a explicação que bate com o saldo real de hoje.
  - O histórico junta operações do spot (inclusive pares contra BTC/ETH/BNB), o "Converter", compras com reais e cripto que entrou de fora (custo pelo preço do dia da entrada). Quando falta algo (a Binance não mostra transferências internas antigas), o cartão da moeda avisa.
  - A **primeira** sincronização busca tudo desde 2020 e leva alguns minutos (a Binance limita essas consultas); as próximas só buscam o que é novo.
- **Período analisado** no topo de "Como cada investimento está indo": 1m, 6m, 1 ano, YTD (desde 1º de janeiro), desde o início ou **Personalizado**, que abre um **calendário** com os dias de **compra em verde** e de **venda em vermelho** (passe o mouse para ver o que foi; um clique marca o início, outro o fim; um dia só também vale). Mostra o resultado de todos os investimentos no período, o CDI do mesmo período, o que entrou e saiu, e em cada cartão quanto rendeu ali (cripto em real e em dólar). "Maior/menor rendimento (R$)" passa a ordenar pelo período, e há "rendimento no período (%)".
  - Conta: valor no fim − valor no começo − o que aplicou + o que resgatou ou vendeu. Títulos seguem o próprio índice entre a compra e hoje, fundos a taxa média deles (estimado); cripto usa o fechamento de cada dia.
  - A sincronização da Binance passa a guardar o preço diário das moedas que você tem desde a primeira compra de cada uma (antes eram só 70 dias).
- Nada disso é recomendação: são as contas de cada título com os índices previstos.
- **Empréstimos, novo cadastro:** botão **Novo empréstimo** em destaque (verde) no topo da tela. O cadastro começa pela **saída do dinheiro**, agora obrigatória: um Pix/TED da conta ou uma **compra no cartão** feita para a pessoa. O valor e a data vêm da saída (não precisa mais digitar). Compra parcelada aparece como uma linha só, com o total, e todas as parcelas (inclusive as que ainda vão chegar na fatura) saem dos gastos como "Empréstimo concedido". Encargos do cartão (IOF, rotativo, seguro) não aparecem na lista. "Nova pessoa" abre ali mesmo, sem sair do cadastro.
- **Comentário nos lançamentos:** em Gastos e Entradas, o detalhe de cada lançamento tem um campo **Comentário** para escrever uma observação sua (ex.: "presente da Ana", "dividido com o João"). O comentário aparece na linha do extrato, entra na busca e na tabela, e a sincronização com o banco não apaga.
- **Entradas com os mesmos filtros de Gastos:** período por botões (Este mês, Mês passado, 3 meses, 12 meses, Outro período), número em destaque comparado com a média dos 3 meses anteriores (verde quando entrou mais), barras mês a mês com o período destacado e "De onde veio" com seta que filtra os lançamentos por tipo.

## 0.10.0 — app para Mac e Windows
- O painel agora tem **app de verdade**: `.dmg` para Mac (Apple Silicon) e instalador `.exe` para Windows, na página de Releases. Não precisa de Python, Docker nem navegador: abre numa janela própria e fecha junto com ela.
- O README tem **links de download direto** ("Baixar para Windows" / "Baixar para Mac") que baixam sempre a versão mais nova com um clique.
- No app, os dados ficam na pasta do usuário (Mac: `~/Library/Application Support/Painel Financeiro`; Windows: `%APPDATA%\Painel Financeiro`), então atualizar ou desinstalar não apaga nada. Quem já usava pelo Python ou Docker copia a pasta de dados e o `.env` para lá (ver README).
- O app não é assinado pela Apple nem pela Microsoft: na primeira abertura o sistema avisa (o README explica como liberar).
- Os jeitos antigos (duplo clique, Python, Docker) continuam funcionando como antes.
- Novo **registro de erros** (`erros.log` na pasta de dados), em qualquer jeito de rodar: guarda com data e detalhe técnico os erros das telas e das sincronizações (Pluggy, Binance, OFX, backup), para investigar falhas que acontecem de vez em quando. Tem tamanho limitado e não sai do computador.
- Windows: arquivos com acento (tema, avisos das contas para revisar) passam a ser lidos e gravados em UTF-8.
- Windows: a janela do app não fica mais em branco. O servidor do painel travava ao carregar o pandas/numpy porque vigiava a janela com uma leitura presa no stdin; agora só espia o pipe.

## 0.9.0 — visual novo e telas reorganizadas
- **Menu agrupado** (Dia a dia, Compromissos, Patrimônio, Painel) e **um endereço por tela** (`?tela=gastos`): recarregar mantém a tela e dá para favoritar.
- **Um número em destaque por tela**, com o seletor de período dentro do bloco: gasto do mês (Visão geral, Gastos), entradas, fatura aberta, sobra prevista, conta do mês e custo por mês do carro (soma de fixos, depreciação e média de combustível; não inclui manutenção).
- **Visão geral:** bloco "Hoje" (saldo, investimentos, a receber com atraso, fatura, dívida), agenda única de recebimentos e vencimentos e **Pendências** (Pix a conferir, gastos sem categoria, contas vencidas sem pagamento, PDFs para revisar, dados desatualizados).
- **Extrato por dia** em Gastos e Entradas, com a seta que abre o lançamento e a correção ali mesmo; mostra por onde passou (cartão ou conta, com o **final do cartão**, só os 4 últimos dígitos).
- **Listas no lugar das tabelas**, botão **Colunas** para escolher os campos e fichas no celular, sem rolagem lateral.
- **Empréstimos e vendas:** "Quem me deve" com **Dar baixa** na linha, **Ficha por pessoa**, fila de **Pix a conferir** (confirmar ou ignorar), simulador, resultado por empréstimo (juros recebidos, pontualidade) e cadastros em passos com resumo ao lado.
- Sem emojis, ícones no menu, datas em dia/mês/ano, números no padrão brasileiro e tema claro/escuro revisados. Nenhuma tabela nova no banco.

## 0.8.0 — gráfico clicável e Pix no crédito
- No gráfico **Gasto mensal por categoria** (Gastos), clicar numa cor mostra logo abaixo os lançamentos daquela categoria (do mês clicado ou do período todo), com total.
- O texto ao passar o mouse nas barras agora mostra o **nome da categoria** na caixa lateral, com o mês e o valor.
- **Pix pago no crédito não conta mais em dobro**: a linha da fatura ("PIX CRED A VISTA…") vira a categoria *Pix no crédito (duplicado)*, que fica fora dos gastos, e vale só o Pix que saiu na conta. Os juros do Pix no crédito continuam contando como gasto. Depois de atualizar, use **Recategorizar** para aplicar nos lançamentos antigos.

## 0.7.0 — entradas
- Nova seção **Entradas**: tudo que entrou na conta (salário, mesada, vendas, outras), com gráfico por mês, total por tipo e lista de lançamentos com filtro e busca. Não conta transferência entre contas suas, resgates nem reembolsos.
- Em **Entradas**, *Transformar entrada em venda*: escolha um Pix recorrente, diga o produto e o nº de parcelas; a venda é criada em **Empréstimos e vendas**, os Pix já recebidos são baixados e as parcelas que faltam ficam a receber, com data e mês de término.
- Em **Entradas**, *Vendas a receber*: parcelas recebidas/faltando, próxima data e quando termina cada venda.

## 0.6.0 — duas contas Pluggy
- Dá para conectar **duas contas da Pluggy ao mesmo tempo** (Configurações → Conexões → *Pluggy — conta 2*): serve para marido e mulher, ou para quem criou uma segunda conta de desenvolvedor depois que o teste de 15 dias da primeira acabou.
- Os dados aparecem juntos; com mais de uma conta, a barra lateral ganha o filtro **Pessoa / conta** (gastos, cartões e saldos).
- Cada conta é coletada separadamente: se uma falhar, a outra continua. Quem usa uma conta só não precisa mudar nada.
- **Não pôde ser testado com duas contas reais da Pluggy** (testes automáticos com a API simulada); relate problemas nas Issues.

## 0.5.0 — abrir com duplo clique
- Novos atalhos `Iniciar.bat` (Windows), `Iniciar.command` (Mac) e `Iniciar.sh` (Linux): preparam o Python e as dependências sozinhos na primeira vez e abrem o painel. Se já estiver aberto, só abrem o navegador.

## 0.4.0 — aviso de versão nova
- O painel avisa na barra lateral quando sai uma versão nova no GitHub, com link para as novidades. Só consulta o GitHub (no máximo a cada 6 horas) e não envia nada seu; dá para desligar em Configurações › Atualizações.

## 0.3.0 — vendas e demonstração
- Tela **Empréstimos e vendas**, com nova aba **Vendas**: venda parcelada de produto ou serviço entra como previsão de entrada (também na Previsão e na Visão geral).
- Baixa automática: Pix da pessoa com o valor de uma parcela em aberto baixa a parcela sozinho (categoria *Venda recebida*, conta como entrada). Pix com outro valor, você lança à mão.
- Dados fictícios de demonstração mais completos (`cli demo`, pasta própria `data-demo`, faixa azul "Demonstração").

## 0.2.0 — produtos nas compras online
- Nova área **Vincular produto** (aba Gastos): diga qual produto foi uma compra; com "loja + valor", toda parcela igual (passada e futura) é marcada sozinha e vai para Compras online.
- O ranking mostra "Compras online › Produto" e a tabela de lançamentos ganhou a coluna Produto.

## 0.1.1 — ajustes em Gastos
- Gráficos mensais mostram o mês por extenso na horizontal (maio/26, junho/26…).
- Corrigido: a tabela "Ranking no período" não mostrava o nome das categorias.

## 0.1.0 — primeira versão
- Aba **Começar**: visão geral do painel e passo a passo para conectar bancos (Pluggy) e Binance.
- Conexões pela tela: Pluggy (Open Finance — Inter, XP e outros) e Binance (chave só de leitura), com teste antes de salvar.
- Gastos por categoria, cartão, previsão, empréstimos (a receber e dívidas com banco), carro e investimentos.
- Contas de consumo por PDF, sem IA: Cemig, Cesama e EDP.
- Backup automático e manual (.zip), tema claro/escuro.
- Visual novo: cartões, tabelas mais legíveis e textos explicativos em listas curtas.
- Somente leitura: o painel nunca paga, transfere nem movimenta dinheiro.
